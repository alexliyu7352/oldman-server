#include "http1.hh"
#include "runtime.hh"
#include "multipart.hh"
#include <cerrno>
#include <chrono>
#include <climits>
#include <csignal>
#include <cstring>
#include <pybind11/pybind11.h>
#include "routes.hh"
#include "utf8.hh"
#include <pybind11/stl.h>
#include <limits>
#include <mutex>
#include <string_view>
#include <variant>
#include <unistd.h>
namespace py = pybind11;

namespace {
py::str decode_latin1(std::string_view value) {
    auto* result = PyUnicode_DecodeLatin1(value.data(), static_cast<Py_ssize_t>(value.size()), nullptr);
    if (!result) throw py::error_already_set();
    return py::reinterpret_steal<py::str>(result);
}

// The characters of a str that is ASCII.
std::string_view ascii_view(PyObject* text) {
    return {reinterpret_cast<const char*>(PyUnicode_1BYTE_DATA(text)), static_cast<size_t>(PyUnicode_GET_LENGTH(text))};
}

struct ApplicationRequest {
    // These are ordinary owned allocations, never reactor objects or a RequestEvent
    // reservation. Python bytes/tuples are created only when a property is read.
    std::string method, target;
    probe::HeaderFields headers;
    std::string body;
    std::string http_version;
    std::pair<std::string, unsigned> client, server;
    uint64_t id = 0;     // the native request, for streamed responses
    unsigned shard = 0;
    bool more_body = false;  // the body is still arriving as application_data events
    uint64_t connection = 0; // (connection id << 16) | shard
    unsigned sequence = 0;   // 1-based position of the request on its connection
    std::string error;       // "<status>:<message>": a protocol error to render, no request
    bool unix_socket = false; // over a unix socket: no client address, server is the path

    ApplicationRequest() = default;
    explicit ApplicationRequest(probe::RequestEvent&& event)
        : method(std::move(event.method)), target(std::move(event.target)),
          headers(std::move(event.headers)), body(std::move(event.body)),
          http_version(std::move(event.http_version)),
          client(std::move(event.client)), server(std::move(event.server)),
          id(event.id), shard(event.shard), more_body(event.parameter == "more"),
          connection(event.connection), sequence(event.sequence), unix_socket(event.unix_socket) {
        if (event.parameter.starts_with("error:")) error = event.parameter.substr(6);
    }
    ApplicationRequest(uint64_t request_id, unsigned request_shard, const std::string& request_method,
                       probe::ApplicationInput&& input)
        : method(request_method), target(std::move(input.target)), headers(std::move(input.headers)),
          http_version(std::move(input.http_version)),
          client(std::move(input.client)), server(std::move(input.server)),
          id(request_id), shard(request_shard), connection(input.connection), sequence(input.sequence),
          unix_socket(input.unix_socket) {}

    ApplicationRequest(py::handle method_value, py::handle target_value,
                       py::handle header_values, py::handle body_value) {
        if (!PyUnicode_CheckExact(method_value.ptr()))
            throw py::type_error("method must be str");
        if (!PyBytes_CheckExact(target_value.ptr()) || !PyBytes_CheckExact(body_value.ptr()))
            throw py::type_error("target and body must be bytes");
        if (!PyTuple_CheckExact(header_values.ptr()))
            throw py::type_error("headers must be a tuple of bytes pairs");
        const auto count = PyTuple_GET_SIZE(header_values.ptr());
        size_t size = 0;
        for (Py_ssize_t i = 0; i < count; ++i) {
            auto* pair = PyTuple_GET_ITEM(header_values.ptr(), i);
            if (!PyTuple_CheckExact(pair) || PyTuple_GET_SIZE(pair) != 2 ||
                !PyBytes_CheckExact(PyTuple_GET_ITEM(pair, 0)) ||
                !PyBytes_CheckExact(PyTuple_GET_ITEM(pair, 1)))
                throw py::type_error("headers must be a tuple of bytes pairs");
            size += static_cast<size_t>(PyBytes_GET_SIZE(PyTuple_GET_ITEM(pair, 0)) +
                                        PyBytes_GET_SIZE(PyTuple_GET_ITEM(pair, 1)));
        }
        method = py::cast<std::string>(method_value);
        target.assign(PyBytes_AS_STRING(target_value.ptr()), PyBytes_GET_SIZE(target_value.ptr()));
        body.assign(PyBytes_AS_STRING(body_value.ptr()), PyBytes_GET_SIZE(body_value.ptr()));
        // The names and values, one after the other; with room for all, so that
        // the views into it stay.
        std::string text;
        text.reserve(size);
        std::vector<probe::HeaderFields::value_type> fields;
        const auto add = [&](PyObject* bytes) {
            text.append(PyBytes_AS_STRING(bytes), static_cast<size_t>(PyBytes_GET_SIZE(bytes)));
            return std::string_view(text).substr(text.size() - static_cast<size_t>(PyBytes_GET_SIZE(bytes)));
        };
        for (Py_ssize_t i = 0; i < count; ++i) {
            auto* pair = PyTuple_GET_ITEM(header_values.ptr(), i);
            const auto name = add(PyTuple_GET_ITEM(pair, 0));
            fields.emplace_back(name, add(PyTuple_GET_ITEM(pair, 1)));
        }
        headers = probe::HeaderFields(fields);
    }

    py::tuple python_headers() const {
        py::tuple out(headers.size());
        size_t i = 0;
        for (const auto& [name, value] : headers) out[i++] = py::make_tuple(py::bytes(name), py::bytes(value));
        return out;
    }

    // Request.headers input: (name.decode("ascii").lower(), value.decode("utf-8",
    // "surrogateescape")) pairs, with the same exceptions, built in one pass. The
    // names are lowercase, as the asyncio server's parser makes them.
    py::list sanic_headers() const {
        py::list out(headers.size());
        std::string lower;
        Py_ssize_t i = 0;
        for (const auto& [name, value] : headers) {
            lower.assign(name);
            for (auto& c : lower)
                if (c >= 'A' && c <= 'Z') c = static_cast<char>(c + ('a' - 'A'));
            auto key = py::reinterpret_steal<py::object>(PyUnicode_DecodeASCII(
                lower.data(), static_cast<Py_ssize_t>(lower.size()), nullptr));
            if (!key) throw py::error_already_set();
            auto text = py::reinterpret_steal<py::object>(PyUnicode_DecodeUTF8(
                value.data(), static_cast<Py_ssize_t>(value.size()), "surrogateescape"));
            if (!text) throw py::error_already_set();
            auto* pair = PyTuple_Pack(2, key.ptr(), text.ptr());
            if (!pair) throw py::error_already_set();
            PyList_SET_ITEM(out.ptr(), i++, pair);
        }
        return out;
    }

    py::str path() const {
        return decode_latin1(std::string_view(target).substr(0, target.find('?')));
    }

    py::str query_string() const {
        const auto separator = target.find('?');
        return decode_latin1(separator == std::string::npos
            ? std::string_view(target).substr(target.size())
            : std::string_view(target).substr(separator + 1));
    }

    // `name` as the headers are compared with it (ASCII case-insensitively). A
    // non-ASCII name raises UnicodeEncodeError (no header can have it).
    static std::string_view sought(py::handle name) {
        if (!PyUnicode_Check(name.ptr())) throw py::type_error("header name must be str");
        if (!PyUnicode_IS_ASCII(name.ptr())) {
            Py_XDECREF(PyUnicode_AsASCIIString(name.ptr()));
            throw py::error_already_set();
        }
        return ascii_view(name.ptr());
    }

    std::optional<std::string_view> find_header(py::handle name) const {
        const auto key = sought(name);
        for (const auto& [header_name, value] : headers)
            if (probe::http1::iequals(header_name, key)) return value;
        return std::nullopt;
    }

    // A header value as sanic_headers() decodes it.
    static py::object sanic_value(std::string_view value) {
        auto text = py::reinterpret_steal<py::object>(PyUnicode_DecodeUTF8(
            value.data(), static_cast<Py_ssize_t>(value.size()), "surrogateescape"));
        if (!text) throw py::error_already_set();
        return text;
    }

    // NativeHeaders lookups: the first value, or all values, of a header.
    py::object sanic_header(py::handle name, py::object fallback) const {
        const auto value = find_header(name);
        return value ? sanic_value(*value) : fallback;
    }

    py::list sanic_header_all(py::handle name) const {
        py::list out;
        const auto key = sought(name);
        for (const auto& [header_name, value] : headers)
            if (probe::http1::iequals(header_name, key)) out.append(sanic_value(value));
        return out;
    }

    py::object header(py::handle name, py::object fallback) const {
        const auto value = find_header(name);
        return value ? py::object(decode_latin1(*value)) : fallback;
    }

    py::object header_bytes(py::handle name, py::object fallback) const {
        const auto value = find_header(name);
        return value ? py::object(py::bytes(*value)) : fallback;
    }

    // validate_sanic_request() followed by the reads a native framework request
    // needs first, in one call: (target, http_version, method, body, more_body).
    py::tuple sanic_request(py::object content) const {
        validate_sanic_request();
        return py::make_tuple(py::bytes(target), py::str(http_version), py::str(method),
                              std::move(content), py::bool_(more_body));
    }

    void validate_sanic_request() const {
        if (http_version.empty() || (client.first.empty() && !unix_socket) || server.first.empty())
            throw py::value_error("native request metadata is required");
        // Lazy Header creation must not postpone the adapter's ASCII-name
        // rejection until a handler happens to read the headers. Only a request
        // that Python made (it has no id) can have such a name: the host's
        // parser takes tokens alone.
        if (id) return;
        for (const auto& [name, value] : headers) {
            for (unsigned char c : name) {
                if (c < 128) continue;
                auto* decoded = PyUnicode_DecodeASCII(name.data(), name.size(), nullptr);
                if (!decoded) throw py::error_already_set();
                Py_DECREF(decoded);
            }
        }
    }
};

// ApplicationRequest as Python sees it: a plain C type rather than a pybind11
// class. One is made for every request, and read a few times: without
// pybind11's type lookups, instance registry and call dispatcher.
struct RequestObject {
    PyObject_HEAD
    probe::BatchSlot* slot;  // where to answer while its connection waits for that (also after the batch)
    // The body of a request of a batch, made as it came (value.body is empty
    // then), and how much there is room for in it; null for another's.
    PyObject* body;
    Py_ssize_t room;
    ApplicationRequest value;
};

PyTypeObject* request_type = nullptr;

const ApplicationRequest& request_of(PyObject* self) {
    return reinterpret_cast<RequestObject*>(self)->value;
}

// The bodies of requests that are over, for those of the next: bytes of more
// than half a KiB are malloc's, and it takes the long way for those past 1 KiB,
// at every request. One is written anew once nobody else has it, which is when
// _PyBytes_Resize changes bytes too; an application that keeps a body has it
// for itself.
struct Bodies {
    // At most `count` of `most` bytes stay: as many as a batch usually has.
    static constexpr Py_ssize_t least = 512, most = 16384;
    static constexpr std::size_t count = 64;
    std::vector<std::pair<PyObject*, Py_ssize_t>> kept;

    // New bytes, and their room; null with an exception set.
    PyObject* make(std::string_view content, Py_ssize_t& room) {
        room = static_cast<Py_ssize_t>(content.size());
        if (!kept.empty() && room >= least && room <= most) {
            const auto [body, had] = kept.back();
            kept.pop_back();
            // (Not one that is much larger: an application may keep it.)
            if (Py_REFCNT(body) == 1 && had >= room && had / 2 <= room) {
                std::memcpy(PyBytes_AS_STRING(body), content.data(), content.size());
                PyBytes_AS_STRING(body)[room] = '\0';
                Py_SET_SIZE(body, room);
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wdeprecated-declarations"
                reinterpret_cast<PyBytesObject*>(body)->ob_shash = -1;
#pragma GCC diagnostic pop
                room = had;
                return body;
            }
            Py_DECREF(body);
        }
        return PyBytes_FromStringAndSize(content.data(), room);
    }
    // Takes the caller's reference.
    void keep(PyObject* body, Py_ssize_t room) {
        if (room < least || room > most || kept.size() >= count) {
            Py_DECREF(body);
            return;
        }
        try {
            kept.emplace_back(body, room);
        } catch (const std::bad_alloc&) {
            Py_DECREF(body);
        }
    }
} bodies;

// A request's body, as bytes.
py::object body_of(PyObject* self) {
    if (auto* body = reinterpret_cast<RequestObject*>(self)->body)
        return py::reinterpret_borrow<py::object>(body);
    return py::bytes(request_of(self).body);
}

// A Python result of `body`, or nullptr with its exception set.
template <class F>
PyObject* guarded(F&& body) {
    try {
        return body().release().ptr();
    } catch (py::error_already_set& error) {
        error.restore();
    } catch (const py::builtin_exception& error) {
        error.set_error();
    } catch (const std::bad_alloc&) {
        PyErr_NoMemory();
    } catch (const std::exception& error) {
        PyErr_SetString(PyExc_RuntimeError, error.what());
    }
    return nullptr;
}

template <class... Args>
py::object make_request(Args&&... args) {
    auto* self = PyObject_New(RequestObject, request_type);
    if (!self) throw py::error_already_set();
    self->slot = nullptr;
    self->body = nullptr;
    try {
        new (&self->value) ApplicationRequest(std::forward<Args>(args)...);
    } catch (...) {
        new (&self->value) ApplicationRequest();  // for the deallocation
        Py_DECREF(self);
        throw;
    }
    return py::reinterpret_steal<py::object>(reinterpret_cast<PyObject*>(self));
}

void request_dealloc(PyObject* self) {
    auto* type = Py_TYPE(self);
    auto* request = reinterpret_cast<RequestObject*>(self);
    if (request->slot) request->slot->holder = nullptr;
    if (request->body) bodies.keep(request->body, request->room);
    request->value.~ApplicationRequest();
    type->tp_free(self);
    Py_DECREF(type);
}

// ApplicationRequest(method, target, headers, body, *, http_version="",
// client=None, server=None). Socket metadata is optional so tests and
// in-process measurement can build complete framework requests without a
// listening runtime.
PyObject* request_new(PyTypeObject*, PyObject* args, PyObject* kwargs) {
    static const char* names[] = {"method", "target", "headers", "body", "http_version", "client", "server",
                                  nullptr};
    PyObject *method, *target, *headers, *body, *version = nullptr, *client = Py_None, *server = Py_None;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "OOOO|$OOO:ApplicationRequest", const_cast<char**>(names),
                                     &method, &target, &headers, &body, &version, &client, &server))
        return nullptr;
    return guarded([&] {
        ApplicationRequest value(method, target, headers, body);
        try {
            if (version) value.http_version = py::cast<std::string>(version);
            if (client != Py_None) value.client = py::cast<std::pair<std::string, unsigned>>(client);
            if (server != Py_None) value.server = py::cast<std::pair<std::string, unsigned>>(server);
        } catch (const py::cast_error&) {
            throw py::type_error("http_version must be str; client and server (host, port) pairs");
        }
        return make_request(std::move(value));
    });
}

// A read-only attribute: Read(request) as a Python object.
template <auto Read>
PyObject* request_get(PyObject* self, void*) {
    return guarded([self] { return py::object(Read(request_of(self))); });
}

// A method without arguments.
template <auto Call>
PyObject* request_call(PyObject* self, PyObject*) {
    return guarded([self] { return py::object(Call(request_of(self))); });
}

// The header lookups' (name, default=None) arguments, by position or keyword.
bool lookup_arguments(PyObject* const* args, Py_ssize_t count, PyObject* keywords, bool with_default,
                      PyObject*& name, PyObject*& fallback) {
    name = nullptr;
    fallback = Py_None;
    if (count > (with_default ? 2 : 1)) {
        PyErr_SetString(PyExc_TypeError, "too many arguments");
        return false;
    }
    if (count > 0) name = args[0];
    if (count > 1) fallback = args[1];
    const auto named = keywords ? PyTuple_GET_SIZE(keywords) : 0;
    for (Py_ssize_t i = 0; i < named; ++i) {
        auto* key = PyTuple_GET_ITEM(keywords, i);
        if (!name && PyUnicode_CompareWithASCIIString(key, "name") == 0) {
            name = args[count + i];
        } else if (with_default && count < 2 && PyUnicode_CompareWithASCIIString(key, "default") == 0) {
            fallback = args[count + i];
        } else {
            PyErr_Format(PyExc_TypeError, "unexpected argument %R", key);
            return false;
        }
    }
    if (!name) {
        PyErr_SetString(PyExc_TypeError, "missing the header name");
        return false;
    }
    return true;
}

template <auto Lookup>
PyObject* request_lookup(PyObject* self, PyObject* const* args, Py_ssize_t count, PyObject* keywords) {
    PyObject *name, *fallback;
    if (!lookup_arguments(args, count, keywords, true, name, fallback)) return nullptr;
    return guarded([&] {
        return py::object(Lookup(request_of(self), name, py::reinterpret_borrow<py::object>(fallback)));
    });
}

PyObject* request_header_all(PyObject* self, PyObject* const* args, Py_ssize_t count, PyObject* keywords) {
    PyObject *name, *fallback;
    if (!lookup_arguments(args, count, keywords, false, name, fallback)) return nullptr;
    return guarded([&] { return request_of(self).sanic_header_all(name); });
}

PyObject* text_or_none(const std::string& value) {
    return guarded([&] { return value.empty() ? py::object(py::none()) : py::object(py::str(value)); });
}

PyObject* address_or_none(const std::pair<std::string, unsigned>& value) {
    return guarded([&] { return value.first.empty() ? py::object(py::none()) : py::cast(value); });
}

using Request = ApplicationRequest;

PyGetSetDef request_attributes[] = {
    {"method", request_get<[](const Request& r) { return py::str(r.method); }>, nullptr, nullptr, nullptr},
    {"target", request_get<[](const Request& r) { return py::bytes(r.target); }>, nullptr, nullptr, nullptr},
    {"headers", request_get<[](const Request& r) { return r.python_headers(); }>, nullptr, nullptr, nullptr},
    {"request_id", request_get<[](const Request& r) { return py::int_(r.id); }>, nullptr, nullptr, nullptr},
    {"shard", request_get<[](const Request& r) { return py::int_(r.shard); }>, nullptr, nullptr, nullptr},
    {"more_body", request_get<[](const Request& r) { return py::bool_(r.more_body); }>, nullptr, nullptr,
     nullptr},
    {"connection", request_get<[](const Request& r) { return py::int_(r.connection); }>, nullptr, nullptr,
     nullptr},
    {"sequence", request_get<[](const Request& r) { return py::int_(r.sequence); }>, nullptr, nullptr, nullptr},
    {"unix_socket", request_get<[](const Request& r) { return py::bool_(r.unix_socket); }>, nullptr, nullptr,
     nullptr},
    {"error", [](PyObject* self, void*) { return text_or_none(request_of(self).error); }, nullptr, nullptr,
     nullptr},
    {"body", [](PyObject* self, void*) { return guarded([self] { return body_of(self); }); }, nullptr, nullptr,
     nullptr},
    {"http_version", request_get<[](const Request& r) { return py::str(r.http_version); }>, nullptr, nullptr,
     nullptr},
    {"client", [](PyObject* self, void*) { return address_or_none(request_of(self).client); }, nullptr,
     nullptr, nullptr},
    {"server", [](PyObject* self, void*) { return address_or_none(request_of(self).server); }, nullptr,
     nullptr, nullptr},
    {"path", request_get<[](const Request& r) { return r.path(); }>, nullptr, nullptr, nullptr},
    {"query_string", request_get<[](const Request& r) { return r.query_string(); }>, nullptr, nullptr,
     nullptr},
    {nullptr, nullptr, nullptr, nullptr, nullptr},
};

constexpr int lookup_flags = METH_FASTCALL | METH_KEYWORDS;

// The framework host's classes (oldman_server.native.host), for sanic_prepare,
// sanic_finish, plain_response and json_response. set_sanic_types() takes them
// once; their slots are read and filled by offset.
struct SanicTypes {
    PyTypeObject* request = nullptr;  // Request
    PyTypeObject* exchange = nullptr;  // _BufferedExchange
    PyObject* unset = nullptr;  // _NATIVE_UNSET
    PyObject* stage_handler = nullptr;  // Stage.HANDLER
    PyObject* parse_url = nullptr;
    PyObject* current = nullptr;  // Request._current
    PyObject* empty = nullptr;
    PyObject* minus_one = nullptr;
    PyObject *zero = nullptr, *one = nullptr, *two = nullptr, *status_ok = nullptr;
    PyTypeObject* http_response = nullptr;  // HTTPResponse
    PyTypeObject* json_response = nullptr;  // JSONResponse (its body is a property)
    PyObject* stage_idle = nullptr;  // Stage.IDLE
    PyObject* sent_types = nullptr;  // _SENT_CONTENT_TYPES: content type -> _sent_content_type()
    PyObject* sent_content_type = nullptr;  // _sent_content_type
    PyObject* json_dumps = nullptr;  // the default encoder
    // Whose response middleware runs: the route's, or else the application's.
    PyTypeObject *route = nullptr, *app = nullptr;
    Py_ssize_t extra = 0, response_middleware = 0, known_credentials = 0;
    // What a Middleware needs to be called, and types.SimpleNamespace.
    PyTypeObject *middleware = nullptr, *plain_context = nullptr;
    Py_ssize_t func = 0, needs_cookie = 0, needs_ctx = 0;
    struct {
        Py_ssize_t body, content_type, status, headers, stream, cookies;
    } h;  // a JSONResponse's too, but its body
    struct {
        Py_ssize_t body, manually_set, initialized, raw_body, use_dumps, use_dumps_kwargs;
    } j;
    struct {
        Py_ssize_t target, raw_url, id, name, app, native_request, headers, transport, conn_info,
            version, method, head, body, ctx, parsed_accept, parsed_args, parsed_not_grouped_args,
            parsed_cookies, parsed_credentials, parsed_files, parsed_form, parsed_forwarded, parsed_json,
            parsed_token, request_middleware_started, response_middleware_started, responded, route, stream,
            protocol, match_info;
    } r;
    struct {
        Py_ssize_t stage, response, request_body, body, max_body, result, failure, native, streaming,
            more_body, request_max_size, request_bytes, response_bytes_left;
    } x;
} sanic;

Py_ssize_t slot_offset(PyTypeObject* type, const char* name) {
    const auto offset = probe::routes::slot_of(type, name);
    if (offset < 0) throw py::type_error(std::string(type->tp_name) + "." + name + " is not a slot");
    return offset;
}

void set_sanic_types(py::handle request, py::handle exchange, py::handle unset, py::handle stage_handler,
                     py::handle current, py::handle http_response,
                     py::handle json_response, py::handle stage_idle, py::handle sent_types,
                     py::handle sent_content_type, py::handle parse_url, py::handle json_dumps,
                     py::handle not_found, py::handle route, py::handle app, py::handle middleware) {
    if (!PyType_Check(request.ptr()) || !PyType_Check(exchange.ptr())
            || !PyContextVar_CheckExact(current.ptr()) || !PyType_Check(http_response.ptr())
            || !PyType_Check(json_response.ptr()) || !PyDict_CheckExact(sent_types.ptr())
            || !PyCallable_Check(sent_content_type.ptr()) || !PyCallable_Check(parse_url.ptr())
            || !PyExceptionClass_Check(not_found.ptr()) || !PyType_Check(route.ptr()) || !PyType_Check(app.ptr())
            || !PyType_Check(middleware.ptr()))
        throw py::type_error("set_sanic_types(Request, _BufferedExchange, unset, Stage.HANDLER, ContextVar, "
                             "HTTPResponse, JSONResponse, Stage.IDLE, dict, _sent_content_type, parse_url, "
                             "json_dumps, NotFound, Route, OldmanServer, Middleware)");
    auto* r = reinterpret_cast<PyTypeObject*>(request.ptr());
    auto* x = reinterpret_cast<PyTypeObject*>(exchange.ptr());
    auto* h = reinterpret_cast<PyTypeObject*>(http_response.ptr());
    auto* j = reinterpret_cast<PyTypeObject*>(json_response.ptr());
    sanic.h = {slot_offset(h, "body"), slot_offset(h, "content_type"), slot_offset(h, "status"),
               slot_offset(h, "_headers"), slot_offset(h, "stream"), slot_offset(h, "_cookies")};
    if (!PyType_IsSubtype(j, h)) throw py::type_error("JSONResponse must be an HTTPResponse");
    sanic.j = {slot_offset(j, "_body"), slot_offset(j, "_body_manually_set"), slot_offset(j, "_initialized"),
               slot_offset(j, "_raw_body"), slot_offset(j, "_use_dumps"), slot_offset(j, "_use_dumps_kwargs")};
    sanic.r = {slot_offset(r, "_target"), slot_offset(r, "raw_url"), slot_offset(r, "_id"),
               slot_offset(r, "_name"), slot_offset(r, "app"), slot_offset(r, "_native_request"),
               slot_offset(r, "_headers"), slot_offset(r, "_transport"), slot_offset(r, "_conn_info"),
               slot_offset(r, "version"), slot_offset(r, "method"), slot_offset(r, "_head"),
               slot_offset(r, "body"), slot_offset(r, "_ctx"), slot_offset(r, "parsed_accept"),
               slot_offset(r, "_parsed_args"), slot_offset(r, "_parsed_not_grouped_args"),
               slot_offset(r, "parsed_cookies"), slot_offset(r, "parsed_credentials"),
               slot_offset(r, "parsed_files"), slot_offset(r, "parsed_form"), slot_offset(r, "parsed_forwarded"),
               slot_offset(r, "parsed_json"), slot_offset(r, "parsed_token"),
               slot_offset(r, "_request_middleware_started"), slot_offset(r, "_response_middleware_started"),
               slot_offset(r, "responded"), slot_offset(r, "route"), slot_offset(r, "stream"),
               slot_offset(r, "_protocol"), slot_offset(r, "_match_info")};
    sanic.x = {slot_offset(x, "stage"), slot_offset(x, "response"), slot_offset(x, "request_body"),
               slot_offset(x, "body"), slot_offset(x, "max_body"), slot_offset(x, "result"),
               slot_offset(x, "failure"), slot_offset(x, "native"), slot_offset(x, "streaming"),
               slot_offset(x, "more_body"), slot_offset(x, "request_max_size"), slot_offset(x, "request_bytes"),
               slot_offset(x, "response_bytes_left")};
    // Kept for the process's life, as the request type is.
    auto keep = [](py::handle value) { return Py_NewRef(value.ptr()); };
    sanic.request = reinterpret_cast<PyTypeObject*>(keep(request));
    sanic.exchange = reinterpret_cast<PyTypeObject*>(keep(exchange));
    sanic.unset = keep(unset);
    sanic.stage_handler = keep(stage_handler);
    sanic.current = keep(current);
    sanic.empty = py::bytes().release().ptr();
    sanic.minus_one = py::int_(-1).release().ptr();
    sanic.zero = py::int_(0).release().ptr();
    sanic.one = py::int_(1).release().ptr();
    sanic.two = py::int_(2).release().ptr();
    sanic.status_ok = py::int_(200).release().ptr();
    sanic.http_response = reinterpret_cast<PyTypeObject*>(keep(http_response));
    sanic.json_response = reinterpret_cast<PyTypeObject*>(keep(json_response));
    sanic.stage_idle = keep(stage_idle);
    sanic.sent_types = keep(sent_types);
    sanic.sent_content_type = keep(sent_content_type);
    sanic.parse_url = keep(parse_url);
    sanic.json_dumps = keep(json_dumps);
    sanic.route = reinterpret_cast<PyTypeObject*>(keep(route));
    sanic.app = reinterpret_cast<PyTypeObject*>(keep(app));
    sanic.extra = slot_offset(sanic.route, "extra");
    sanic.response_middleware = slot_offset(sanic.app, "response_middleware");
    sanic.known_credentials = slot_offset(sanic.app, "known_credentials");
    sanic.middleware = reinterpret_cast<PyTypeObject*>(keep(middleware));
    sanic.func = slot_offset(sanic.middleware, "func");
    sanic.needs_cookie = slot_offset(sanic.middleware, "needs_cookie");
    sanic.needs_ctx = slot_offset(sanic.middleware, "needs_ctx");
    sanic.plain_context = reinterpret_cast<PyTypeObject*>(keep(py::module_::import("types").attr("SimpleNamespace")));
    probe::routes::requests = {sanic.request, sanic.r.target, sanic.r.method, sanic.r.app, sanic.r.route,
                               sanic.r.match_info, sanic.r.body, sanic.r.stream, keep(not_found), sanic.exchange,
                               {sanic.x.body, sanic.x.request_body, sanic.x.more_body, sanic.x.request_max_size}};
}

inline PyObject* slot(PyObject* object, Py_ssize_t offset) {
    return *reinterpret_cast<PyObject**>(reinterpret_cast<char*>(object) + offset);
}

// A slot that may hold a value already.
inline void replace(PyObject* object, Py_ssize_t offset, PyObject* value) {
    Py_XSETREF(*reinterpret_cast<PyObject**>(reinterpret_cast<char*>(object) + offset), Py_NewRef(value));
}

// A slot of an object just allocated (NULL until filled).
inline void fill(PyObject* object, Py_ssize_t offset, PyObject* value) {
    *reinterpret_cast<PyObject**>(reinterpret_cast<char*>(object) + offset) = Py_NewRef(value);
}

// NativeHeaders (oldman_server.compat) reads the native request until it needs
// a Header. What is asked most is answered here; all else, errors included, by
// the method in Python in whose place this one is.
struct HeaderLookups {
    PyTypeObject* type = nullptr;
    Py_ssize_t native = 0, header = 0;
    PyObject *get = nullptr, *getitem = nullptr, *contains = nullptr, *truth = nullptr;  // those in Python
} lookups;

// The native request that has the headers of `self`; null if Python answers.
const ApplicationRequest* unchanged(PyObject* self) {
    PyObject* native = slot(self, lookups.native);
    if (slot(self, lookups.header) != Py_None || !native || !Py_IS_TYPE(native, request_type)) return nullptr;
    return &request_of(native);
}

// The native request that has the headers of a Request; null once they have been changed.
const ApplicationRequest* headers_sent(PyObject* request) {
    PyObject* headers = slot(request, sanic.r.headers);
    if (headers == sanic.unset) {  // not read yet
        PyObject* native = slot(request, sanic.r.native_request);
        return native && Py_IS_TYPE(native, request_type) ? &request_of(native) : nullptr;
    }
    return headers && lookups.type && Py_IS_TYPE(headers, lookups.type) ? unchanged(headers) : nullptr;
}

// Whether the header `key` was looked for here, and its value.
bool looked_up(PyObject* self, PyObject* key, std::optional<std::string_view>& value) {
    const auto* request = unchanged(self);
    if (!request || !PyUnicode_Check(key) || !PyUnicode_IS_ASCII(key)) return false;
    value = request->find_header(key);
    return true;
}

// self.function(...), for a method in Python that a native one is in the place of.
PyObject* in_python(PyObject* function, PyObject* self, PyObject* const* args, Py_ssize_t count, PyObject* keywords) {
    PyObject* method = PyMethod_New(function, self);
    PyObject* result = method ? PyObject_Vectorcall(method, args, static_cast<size_t>(count), keywords) : nullptr;
    Py_XDECREF(method);
    return result;
}

// Puts a native method in the place of the one in Python, which it returns.
PyObject* take_place(PyTypeObject* type, PyMethodDef& method) {
    const py::handle owner(reinterpret_cast<PyObject*>(type));
    py::object function = owner.attr(method.ml_name);
    auto native = py::reinterpret_steal<py::object>(PyDescr_NewMethod(type, &method));
    if (!native) throw py::error_already_set();
    owner.attr(method.ml_name) = native;
    return function.release().ptr();
}

PyObject* headers_get(PyObject* self, PyObject* const* args, Py_ssize_t count, PyObject* keywords) {
    std::optional<std::string_view> value;
    if (keywords || count < 1 || count > 2 || !looked_up(self, args[0], value))
        return in_python(lookups.get, self, args, count, keywords);
    if (value) return guarded([&] { return ApplicationRequest::sanic_value(*value); });
    return Py_NewRef(count == 2 ? args[1] : Py_None);
}

PyObject* headers_getitem(PyObject* self, PyObject* key) {
    std::optional<std::string_view> value;
    if (looked_up(self, key, value) && value)
        return guarded([&] { return ApplicationRequest::sanic_value(*value); });
    return PyObject_CallFunctionObjArgs(lookups.getitem, self, key, nullptr);
}

PyObject* headers_contains(PyObject* self, PyObject* key) {
    std::optional<std::string_view> value;
    if (looked_up(self, key, value)) return PyBool_FromLong(value.has_value());
    return PyObject_CallFunctionObjArgs(lookups.contains, self, key, nullptr);
}

PyObject* headers_bool(PyObject* self, PyObject*) {
    if (const auto* request = unchanged(self)) return PyBool_FromLong(request->headers.size() != 0);
    return PyObject_CallOneArg(lookups.truth, self);
}

PyMethodDef header_methods[] = {
    {"get", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(headers_get)), lookup_flags, nullptr},
    {"__getitem__", headers_getitem, METH_O, nullptr},
    {"__contains__", headers_contains, METH_O, nullptr},
    {"__bool__", headers_bool, METH_NOARGS, nullptr},
};

void set_header_lookups(py::handle type) {
    if (!PyType_Check(type.ptr())) throw py::type_error("set_header_lookups(NativeHeaders)");
    if (type.ptr() == reinterpret_cast<PyObject*>(lookups.type)) return;  // has them
    auto* headers = reinterpret_cast<PyTypeObject*>(Py_NewRef(type.ptr()));
    lookups = {headers, slot_offset(headers, "_native"), slot_offset(headers, "_header")};
    PyObject** const kept[] = {&lookups.get, &lookups.getitem, &lookups.contains, &lookups.truth};
    for (size_t i = 0; i < std::size(header_methods); ++i) *kept[i] = take_place(headers, header_methods[i]);
}

// The getter of Request.headers (request/types.py).
PyObject* request_headers(PyObject*, PyObject* request) {
    PyObject* headers = PyObject_TypeCheck(request, sanic.request) ? slot(request, sanic.r.headers) : nullptr;
    if (!headers) return PyObject_GetAttrString(request, "_headers");  // raises
    if (headers != sanic.unset) return Py_NewRef(headers);
    PyObject* native = slot(request, sanic.r.native_request);
    if (!native) return PyObject_GetAttrString(request, "_native_request");  // raises
    headers = lookups.type->tp_alloc(lookups.type, 0);
    if (!headers) return nullptr;
    fill(headers, lookups.native, native);
    fill(headers, lookups.header, Py_None);
    replace(request, sanic.r.headers, headers);
    return headers;
}

// CookieRequestParameters.get() (oldman_server.cookies.request).
struct CookieLookup {
    PyTypeObject* type = nullptr;
    PyObject *get = nullptr, *with_prefixes = nullptr;  // the one in Python, and _known_with_prefixes
} cookie_lookup;

PyObject* cookies_get(PyObject* self, PyObject* const* args, Py_ssize_t count, PyObject* keywords) {
    const auto python = [&] { return in_python(cookie_lookup.get, self, args, count, keywords); };
    if (keywords ? count != 1 || PyTuple_GET_SIZE(keywords) != 1
                       || PyUnicode_CompareWithASCIIString(PyTuple_GET_ITEM(keywords, 0), "default")
                 : count < 1 || count > 2) return python();
    if (!Py_IS_TYPE(self, cookie_lookup.type) || !PyUnicode_CheckExact(args[0])) return python();
    PyObject* values = nullptr;
    if (PyDict_GET_SIZE(self)) {
        const auto prefixed = py::reinterpret_steal<py::object>(PyObject_GetItem(cookie_lookup.with_prefixes, args[0]));
        if (!prefixed) return nullptr;
        for (auto* name : {PyTuple_GET_ITEM(prefixed.ptr(), 0), PyTuple_GET_ITEM(prefixed.ptr(), 1), args[0]}) {
            values = PyDict_GetItemWithError(self, name);
            if (values) break;
            if (PyErr_Occurred()) return nullptr;
        }
    }
    if (!values) return Py_NewRef(count == 2 || keywords ? args[1] : Py_None);
    if (!PyList_CheckExact(values) || !PyList_GET_SIZE(values)) return python();
    return Py_NewRef(PyList_GET_ITEM(values, 0));
}

PyMethodDef cookie_get = {"get", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(cookies_get)), lookup_flags, nullptr};

void set_cookie_lookup(py::type type, py::object with_prefixes) {
    auto* parameters = reinterpret_cast<PyTypeObject*>(type.release().ptr());
    cookie_lookup = {parameters, take_place(parameters, cookie_get), with_prefixes.release().ptr()};
}

// parse_cookie_as(raw, kind) (oldman_server.cookies.request), or None for what it is left
// to parse itself: a str that is not ASCII, a value in quotes with a backslash, and a
// kind that makes its objects in another way than dict.
PyObject* parse_cookie(PyObject*, PyObject* const* args, Py_ssize_t count) {
    using probe::multipart::detail::strip, probe::multipart::detail::token;
    if (count != 2) {
        PyErr_SetString(PyExc_TypeError, "parse_cookie(raw, kind)");
        return nullptr;
    }
    PyObject* const raw = args[0];
    auto* const kind = reinterpret_cast<PyTypeObject*>(args[1]);
    if (!PyUnicode_Check(raw) || !PyUnicode_IS_ASCII(raw) || !PyType_Check(args[1])
        || kind->tp_new != PyDict_Type.tp_new || kind->tp_init != PyDict_Type.tp_init) Py_RETURN_NONE;
    return guarded([&]() -> py::object {
        const auto all = ascii_view(raw);
        const auto str = [](std::string_view text) {
            // Python has the strings of one character already.
            auto made = py::reinterpret_steal<py::object>(
                text.size() == 1 ? PyUnicode_FromOrdinal(static_cast<unsigned char>(text[0]))
                                 : PyUnicode_New(static_cast<Py_ssize_t>(text.size()), 127));
            if (!made) throw py::error_already_set();
            if (text.size() > 1) std::memcpy(PyUnicode_1BYTE_DATA(made.ptr()), text.data(), text.size());
            return made;
        };
        auto cookies = py::reinterpret_steal<py::object>(kind->tp_new(kind, py::tuple().ptr(), nullptr));
        if (!cookies) throw py::error_already_set();
        for (size_t at = 0; at <= all.size();) {
            const auto end = std::min(all.find(';', at), all.size());
            const auto part = all.substr(at, end - at);
            at = end + 1;
            const auto equals = part.find('=');
            auto name = strip(part.substr(0, equals)), value = part.substr(0, 0);
            if (equals != std::string_view::npos) value = strip(part.substr(equals + 1));
            else if (name.empty()) continue;
            else std::swap(name, value);  // a value without a name
            if (!std::ranges::all_of(name, token)) continue;
            if (value.size() > 2 && value.front() == '"' && value.back() == '"') {
                if (value.find('\\') != std::string_view::npos) return py::none();
                value = value.substr(1, value.size() - 2);
            }
            const auto key = str(name), text = str(value);
            py::list values(1);
            PyList_SET_ITEM(values.ptr(), 0, Py_NewRef(text.ptr()));
            PyObject* others = PyDict_SetDefault(cookies.ptr(), key.ptr(), values.ptr());
            if (!others || (others != values.ptr() && PyList_Append(others, text.ptr()) < 0))
                throw py::error_already_set();
        }
        return cookies;
    });
}

PyMethodDef header_functions[] = {
    {"request_headers", request_headers, METH_O, nullptr},
    {"parse_cookie", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(parse_cookie)), METH_FASTCALL, nullptr},
    {}};

// A target that Request keeps as it came (_plain_target in request/types.py):
// a path, and perhaps a query, which parse_url() would find to end where the
// first "?" is.
bool plain_target(std::string_view target) {
    if (target.empty() || target.front() != '/') return false;
    if (target.size() < 8) {
        bool plain = true;
        for (const unsigned char c : target) plain &= c > ' ' && c < 0x7f && c != '#';
        return plain;
    }
    // Eight at a time, the last eight perhaps twice. In `other` the high bit of
    // some byte is set when one of them is not below 0x7f, or below "!", or "#".
    constexpr std::uint64_t ones = 0x0101010101010101u, high = 0x80 * ones;
    std::uint64_t other = 0;
    const auto look = [&](std::size_t at) {
        std::uint64_t eight;
        std::memcpy(&eight, target.data() + at, 8);
        const auto hash = eight ^ '#' * ones;
        other |= eight | (eight + ones) | ((eight - '!' * ones) & ~eight) | ((hash - ones) & ~hash);
    };
    for (std::size_t at = 0; at + 8 < target.size(); at += 8) look(at);
    look(target.size() - 8);
    return !(other & high);
}

// request.sanic_prepare(app, max_body, request_max_size, type): the Request (of
// that type: host.py's _changes_request allows it) and
// _BufferedExchange the framework host makes for this request, with the
// same slots Request._from_native_fields and _BufferedExchange.__init__
// assign (request.stream is the exchange), and the token of setting
// Request._current to the Request. None, with nothing made or set, when the
// target is not a URL or too long: the Python path raises.
PyObject* request_sanic_prepare(PyObject* self, PyObject* const* args, Py_ssize_t nargs) {
    if (!sanic.request) {
        PyErr_SetString(PyExc_RuntimeError, "set_sanic_types() was not called");
        return nullptr;
    }
    auto* const type = nargs == 4 && PyType_Check(args[3]) ? reinterpret_cast<PyTypeObject*>(args[3]) : nullptr;
    // Its slots are filled at the offsets of Request's, which every subclass has.
    if (!type || !PyType_IsSubtype(type, sanic.request)) {
        PyErr_SetString(PyExc_TypeError, "sanic_prepare(app, max_body, request_max_size, a type of Request)");
        return nullptr;
    }
    return guarded([&]() -> py::object {
        const Request& r = request_of(self);
        r.validate_sanic_request();
        if (r.target.size() > 65535) return py::none();
        py::bytes url(r.target);
        py::object target = url;
        if (!plain_target(r.target)) {
            target = py::reinterpret_steal<py::object>(PyObject_CallOneArg(sanic.parse_url, url.ptr()));
            if (!target) {
                PyErr_Clear();
                return py::none();
            }
        }
        py::str version(r.http_version), method(r.method);
        const py::object body = body_of(self);
        auto match_info = py::reinterpret_steal<py::object>(PyDict_New());
        // object.__new__(type)
        auto request = py::reinterpret_steal<py::object>(PyBaseObject_Type.tp_new(type, py::tuple().ptr(), nullptr));
        auto exchange = py::reinterpret_steal<py::object>(sanic.exchange->tp_alloc(sanic.exchange, 0));
        if (!match_info || !request || !exchange) throw py::error_already_set();
        PyObject* q = request.ptr();
        PyObject* x = exchange.ptr();
        const auto& o = sanic.r;
        fill(q, o.target, target.ptr());
        fill(q, o.raw_url, url.ptr());
        fill(q, o.id, Py_None);
        fill(q, o.name, Py_None);
        fill(q, o.app, args[0]);
        fill(q, o.native_request, self);
        fill(q, o.headers, sanic.unset);
        fill(q, o.transport, sanic.unset);
        fill(q, o.conn_info, sanic.unset);
        fill(q, o.version, version.ptr());
        fill(q, o.method, method.ptr());
        fill(q, o.head, sanic.unset);
        fill(q, o.body, sanic.empty);
        fill(q, o.ctx, Py_None);
        fill(q, o.parsed_accept, Py_None);
        fill(q, o.parsed_args, sanic.unset);
        fill(q, o.parsed_not_grouped_args, sanic.unset);
        fill(q, o.parsed_cookies, Py_None);
        fill(q, o.parsed_credentials, Py_None);
        fill(q, o.parsed_files, Py_None);
        fill(q, o.parsed_form, Py_None);
        fill(q, o.parsed_forwarded, Py_None);
        fill(q, o.parsed_json, Py_None);
        fill(q, o.parsed_token, Py_None);
        fill(q, o.request_middleware_started, Py_False);
        fill(q, o.response_middleware_started, Py_False);
        fill(q, o.responded, Py_False);
        fill(q, o.route, Py_None);
        fill(q, o.stream, x);
        fill(q, o.protocol, Py_None);
        fill(q, o.match_info, match_info.ptr());
        const auto& e = sanic.x;
        PyObject* more_body = r.more_body ? Py_True : Py_False;
        fill(x, e.stage, sanic.stage_handler);
        fill(x, e.response, Py_None);
        fill(x, e.request_body, PyBytes_GET_SIZE(body.ptr()) ? Py_True : more_body);  // bool(body) or more_body
        fill(x, e.body, body.ptr());
        fill(x, e.max_body, args[1]);
        fill(x, e.result, Py_None);
        fill(x, e.failure, Py_None);
        fill(x, e.native, self);
        fill(x, e.streaming, Py_None);
        fill(x, e.more_body, more_body);
        fill(x, e.request_max_size, args[2]);
        fill(x, e.request_bytes, sanic.minus_one);
        fill(x, e.response_bytes_left, Py_None);
        auto prepared = py::reinterpret_steal<py::object>(PyTuple_New(3));
        if (!prepared) throw py::error_already_set();
        PyObject* token = PyContextVar_Set(sanic.current, q);  // last: nothing can fail after it
        if (!token) throw py::error_already_set();
        PyTuple_SET_ITEM(prepared.ptr(), 0, request.release().ptr());
        PyTuple_SET_ITEM(prepared.ptr(), 1, exchange.release().ptr());
        PyTuple_SET_ITEM(prepared.ptr(), 2, token);
        return prepared;
    });
}

// stats[key] += 1 for one of an Engine's counters; -1 with an exception set.
int count(PyObject* stats, PyObject* key) {
    PyObject* value = PyDict_GetItemWithError(stats, key);
    if (!value) {
        if (!PyErr_Occurred()) PyErr_SetObject(PyExc_KeyError, key);
        return -1;
    }
    static PyObject* const one = PyLong_FromLong(1);  // a small int: immortal
    PyObject* next = PyNumber_Add(value, one);
    if (!next) return -1;
    const int stored = PyDict_SetItem(stats, key, next);
    Py_DECREF(next);
    return stored;
}

// Requests settled since Batch::run began, which counts them at its end; null
// outside it.
long* settled_in_batch = nullptr;

// The serving Engine's request registries and answer queue, while it serves
// (set_application_state): sanic_finish settles a request there as
// Engine._application_finished does.
struct ApplicationState {
    PyObject *engine = nullptr, *tasks = nullptr, *inbound = nullptr, *timeouts = nullptr, *lost = nullptr,
             *terminal = nullptr, *returns = nullptr, *stats = nullptr, *call_soon = nullptr;
    PyObject *scheduled = nullptr, *flush = nullptr, *finished = nullptr;  // attribute and stats names
} application;

void clear_application_state(py::handle engine) {
    if (application.engine != engine.ptr()) return;
    for (auto* field : {&application.engine, &application.tasks, &application.inbound, &application.timeouts,
                        &application.lost, &application.terminal, &application.returns, &application.stats,
                        &application.call_soon})
        Py_CLEAR(*field);
}

void set_application_state(py::handle engine, py::handle tasks, py::handle inbound, py::handle timeouts,
                           py::handle lost, py::handle terminal, py::handle returns, py::handle stats,
                           py::handle call_soon) {
    if (!PyDict_CheckExact(tasks.ptr()) || !PyDict_CheckExact(inbound.ptr()) || !PySet_CheckExact(timeouts.ptr())
            || !PySet_CheckExact(lost.ptr()) || !PySet_CheckExact(terminal.ptr())
            || !PyList_CheckExact(returns.ptr()) || !PyDict_CheckExact(stats.ptr())
            || !PyCallable_Check(call_soon.ptr()))
        throw py::type_error("set_application_state(engine, dict, dict, set, set, set, list, dict, call_soon)");
    if (!application.scheduled) {
        application.scheduled = PyUnicode_InternFromString("_application_flush_scheduled");
        application.flush = PyUnicode_InternFromString("_flush_application");
        application.finished = PyUnicode_InternFromString("python_application_finished");
        if (!application.scheduled || !application.flush || !application.finished)
            throw py::error_already_set();
    }
    auto set = [](PyObject*& field, py::handle value) { Py_XSETREF(field, Py_NewRef(value.ptr())); };
    set(application.engine, engine);
    set(application.tasks, tasks);
    set(application.inbound, inbound);
    set(application.timeouts, timeouts);
    set(application.lost, lost);
    set(application.terminal, terminal);
    set(application.returns, returns);
    set(application.stats, stats);
    set(application.call_soon, call_soon);
}

bool checked_http_response_fields(PyObject* status, PyObject* body, PyObject* headers,
                                  size_t max_response_bytes, probe::RequestDecision& decision,
                                  bool bytes_headers, bool no_body_statuses, bool upgrade);

// The encoded header lines of a response's headers tuple, for the tuples
// _sent_content_type keeps (one per content type): checked and encoded once.
// nullptr when they are not valid or frame the response.
const std::string* prepared_lines(PyObject* headers) {
    static std::unordered_map<PyObject*, std::unique_ptr<std::string>> known;  // each key held
    if (auto found = known.find(headers); found != known.end()) return found->second.get();
    if (known.size() >= 1024) return nullptr;
    probe::RequestDecision decision{};
    std::unique_ptr<std::string> lines;
    if (checked_http_response_fields(sanic.status_ok, sanic.empty, headers, 0, decision, true, true, false)) {
        lines = std::make_unique<std::string>();
        for (const auto& [name, value] : decision.headers) {
            if (probe::http1::iequals(name, "connection") || probe::http1::iequals(name, "content-length") ||
                probe::http1::iequals(name, "transfer-encoding"))
                continue;
            lines->append(name).append(": ").append(value).append("\r\n");
        }
    }
    return known.emplace(Py_NewRef(headers), std::move(lines)).first->second.get();
}

// Whether a request's connection waits in its slot, and an answer with this
// body goes there: a large one is written from its own buffer.
bool answers_slot(const probe::BatchSlot* slot, PyObject* body) {
    return slot && slot->state == probe::BatchSlot::running && PyBytes_CheckExact(body)
           && PyBytes_GET_SIZE(body) < 16384;
}

// Where an answer went: through the queue (still to be done); into its slot,
// where its batch finds it; or there after its batch, as the first since the
// Engine's last flush, which one has to be scheduled for.
enum class Answered { no, yes, flush };

// Answers a request whose connection waits in its slot; `no` when it does not,
// or the answer is not valid (it goes through the queue).
// cors: its CORS policy, as RequestDecision::cors.
Answered answer_slot(probe::BatchSlot* slot, PyObject* status, PyObject* body, PyObject* headers, unsigned cors) {
    if (!answers_slot(slot, body)) return Answered::no;
    probe::RequestDecision decision{};
    try {
        if (!checked_http_response_fields(status, body, headers, slot->config->max_response_bytes, decision,
                                          slot->config->inline_bytes_headers,
                                          slot->config->application_dispatch_all, false))
            return Answered::no;
        slot->code = decision.code;
        slot->cors = cors;
        slot->body = std::move(decision.body);
        slot->headers = std::move(decision.headers);
        slot->lines = nullptr;
        return slot->answer() ? Answered::flush : Answered::yes;
    } catch (...) {
        PyErr_Clear();  // raised again where the queue checks it
        return Answered::no;
    }
}

// The same for request_sanic_finish, which has checked the status and the
// body, with the headers of a content type _sent_content_type keeps.
Answered answer_slot_prepared(probe::BatchSlot* slot, PyObject* status, PyObject* body, PyObject* headers,
                              unsigned cors) {
    if (!answers_slot(slot, body)) return Answered::no;
    const long code = PyLong_AsLong(status);
    try {  // the caller is a C function: out of memory must not go through it
        const auto* lines = prepared_lines(headers);
        if (!lines || code > 599) return Answered::no;
        slot->body.assign(PyBytes_AS_STRING(body), static_cast<size_t>(PyBytes_GET_SIZE(body)));
        slot->code = static_cast<int>(code);
        slot->cors = cors;
        slot->lines = lines;
        return slot->answer() ? Answered::flush : Answered::yes;
    } catch (...) {
        PyErr_Clear();
        return Answered::no;
    }
}

// request.answer((status, body, headers[, cors << 8, -1])): answer_slot, for
// Engine._application_finished: 0 when the queue is to take it (also another
// kind of decision, and one with a length of its own), or ANSWERED_FLUSH when a
// flush is to be scheduled for it.
PyObject* request_answer(PyObject* self, PyObject* result) {
    const Py_ssize_t size = PyTuple_CheckExact(result) ? PyTuple_GET_SIZE(result) : 0;
    unsigned cors = 0;
    if (size == 5) {
        const long kind = PyLong_AsLong(PyTuple_GET_ITEM(result, 3));
        const long length = PyLong_AsLong(PyTuple_GET_ITEM(result, 4));
        PyErr_Clear();  // both are ints, from _with_cors and _cached
        if (kind < 0 || kind > INT_MAX || (kind & 0xff) != probe::DecisionKind::complete || length != -1)
            return PyLong_FromLong(long(Answered::no));
        cors = static_cast<unsigned>(kind >> 8);
    } else if (size != 3) {
        return PyLong_FromLong(long(Answered::no));
    }
    return PyLong_FromLong(long(answer_slot(reinterpret_cast<RequestObject*>(self)->slot, PyTuple_GET_ITEM(result, 0),
                                            PyTuple_GET_ITEM(result, 1), PyTuple_GET_ITEM(result, 2), cors)));
}

// Engine._application_finished(id, shard, (status, body, headers), request),
// or its answer named policy `cors` by _with_cors, for the Engine in
// `application`; -1 with an exception set on failure. kept: the headers are a
// tuple _sent_content_type keeps.
int settle(probe::BatchSlot* slot, PyObject* id, PyObject* shard, PyObject* status, PyObject* body,
           PyObject* headers, bool kept, unsigned cors) {
    auto discard_key = [&](PyObject* dict) {
        if (!PyDict_GET_SIZE(dict)) return 0;
        if (PyDict_GetItemWithError(dict, id)) return PyDict_DelItem(dict, id);
        return PyErr_Occurred() ? -1 : 0;
    };
    auto discard = [&](PyObject* set) { return PySet_GET_SIZE(set) ? PySet_Discard(set, id) : 0; };
    if (discard_key(application.tasks) < 0 || discard_key(application.inbound) < 0
            || discard(application.timeouts) < 0 || discard(application.lost) < 0)
        return -1;
    const int answered = discard(application.terminal);  // already answered natively
    if (answered < 0) return -1;
    auto there = answered ? Answered::yes : Answered::no;
    if (!answered && kept) there = answer_slot_prepared(slot, status, body, headers, cors);
    if (there == Answered::no) there = answer_slot(slot, status, body, headers, cors);
    if (there == Answered::no) {
        PyObject* item = cors ? Py_BuildValue("OOOOOIi", id, shard, status, body, headers, cors << 8, -1)
                              : PyTuple_Pack(5, id, shard, status, body, headers);
        if (!item) return -1;
        const int appended = PyList_Append(application.returns, item);
        Py_DECREF(item);
        if (appended < 0) return -1;
    }
    if (there != Answered::yes) {
        PyObject* scheduled = PyObject_GetAttr(application.engine, application.scheduled);
        if (!scheduled) return -1;
        const int truth = PyObject_IsTrue(scheduled);
        Py_DECREF(scheduled);
        if (truth < 0) return -1;
        if (!truth) {  // the Engine's flush as it is now (once per batch)
            if (PyObject_SetAttr(application.engine, application.scheduled, Py_True) < 0) return -1;
            PyObject* flush = PyObject_GetAttr(application.engine, application.flush);
            if (!flush) return -1;
            PyObject* handle = PyObject_CallOneArg(application.call_soon, flush);
            Py_DECREF(flush);
            if (!handle) return -1;
            Py_DECREF(handle);
        }
    }
    if (settled_in_batch) {
        ++*settled_in_batch;
        return 0;
    }
    return count(application.stats, application.finished);
}

// The headers of an HTTPResponse or a JSONResponse: set_response_headers() takes
// what it needs from Python.
struct ResponseHeaders {
    PyTypeObject* header = nullptr;  // Header
    PyObject* known = nullptr;  // _ENCODED_HEADERS: (name, value) -> _encode_header()
    PyObject *cached = nullptr, *encode = nullptr;  // _cached_header, _encode_header
    PyObject* encode_headers = nullptr;  // _BufferedExchange._encode_headers
} response_headers;

void set_response_headers(py::handle header, py::handle known, py::handle cached, py::handle encode,
                          py::handle encode_headers) {
    if (!PyType_Check(header.ptr()) || !PyDict_CheckExact(known.ptr()) || !PyCallable_Check(cached.ptr())
            || !PyCallable_Check(encode.ptr()) || !PyCallable_Check(encode_headers.ptr()))
        throw py::type_error("set_response_headers(Header, dict, _cached_header, _encode_header, "
                             "_BufferedExchange._encode_headers)");
    response_headers = {reinterpret_cast<PyTypeObject*>(Py_NewRef(header.ptr())), Py_NewRef(known.ptr()),
                        Py_NewRef(cached.ptr()), Py_NewRef(encode.ptr()), Py_NewRef(encode_headers.ptr())};
}

// keep_headers(headers): what a response keeps of the headers it is given until
// they are read: a flat tuple for a dict whose names are str, and otherwise a
// Header, which refuses other names.
PyObject* keep_headers(PyObject*, PyObject* headers) {
    if (PyDict_CheckExact(headers)) {
        PyObject* kept = PyTuple_New(2 * PyDict_GET_SIZE(headers));
        if (!kept) return nullptr;
        Py_ssize_t at = 0, i = 0;
        for (PyObject *name, *value; PyDict_Next(headers, &at, &name, &value);) {
            if (!PyUnicode_CheckExact(name)) break;
            PyTuple_SET_ITEM(kept, i++, Py_NewRef(name));
            PyTuple_SET_ITEM(kept, i++, Py_NewRef(value));
        }
        if (i == PyTuple_GET_SIZE(kept)) return kept;
        Py_DECREF(kept);
    }
    return PyObject_CallOneArg(reinterpret_cast<PyObject*>(response_headers.header), headers);
}

struct EncodedHeaders {
    py::object pairs;  // a tuple of (name, value), both bytes, without Content-Length
    py::list lengths;  // its values
};

// BaseHTTPResponse.processed_headers for `response`, encoded. With has_body (as
// its status has one) its content type is among its headers from then on.
EncodedHeaders encode_headers(PyObject* response, bool has_body) {
    static PyObject* const content_type_name = PyUnicode_InternFromString("content-type");
    static PyObject* const setdefault = PyUnicode_InternFromString("setdefault");
    static PyObject* const items = PyUnicode_InternFromString("items");
    auto owned = [](PyObject* made) {
        if (!made) throw py::error_already_set();
        return py::reinterpret_steal<py::object>(made);
    };
    auto attribute = [&](Py_ssize_t offset, const char* name) {
        PyObject* value = slot(response, offset);
        return value ? py::reinterpret_borrow<py::object>(value) : py::object(py::handle(response).attr(name));
    };
    auto headers = attribute(sanic.h.headers, "_headers");
    const auto content_type = attribute(sanic.h.content_type, "content_type");
    has_body = has_body && !content_type.is_none();
    const bool flat = headers.is_none() || PyTuple_CheckExact(headers.ptr());
    py::object pairs;  // an iterator over the (name, value) of a Header
    if (flat) {
        const Py_ssize_t size = headers.is_none() ? 0 : PyTuple_GET_SIZE(headers.ptr());
        bool add = has_body;
        for (Py_ssize_t i = 0; add && i < size; i += 2)
            add = !probe::http1::iequals(ApplicationRequest::sought(PyTuple_GET_ITEM(headers.ptr(), i)),
                                         "content-type");
        if (add || headers.is_none()) {
            py::tuple more(size + (add ? 2 : 0));
            for (Py_ssize_t i = 0; i < size; ++i) more[i] = py::handle(PyTuple_GET_ITEM(headers.ptr(), i));
            if (add) more[size] = py::handle(content_type_name), more[size + 1] = content_type;
            headers = std::move(more);
            replace(response, sanic.h.headers, headers.ptr());
        }
    } else {
        if (has_body)
            owned(PyObject_CallMethodObjArgs(headers.ptr(), setdefault, content_type_name, content_type.ptr(), nullptr));
        pairs = owned(PyObject_GetIter(owned(PyObject_CallMethodNoArgs(headers.ptr(), items)).ptr()));
    }
    const Py_ssize_t count = flat ? PyTuple_GET_SIZE(headers.ptr()) / 2 : PyObject_Size(headers.ptr());
    if (count < 0) throw py::error_already_set();
    EncodedHeaders out{owned(PyTuple_New(count)), py::list()};
    Py_ssize_t used = 0, bytes = 0;
    for (Py_ssize_t i = 0; !flat || i < count; ++i) {
        // (name, value), the key of _ENCODED_HEADERS.
        py::object key;
        if (flat) {
            key = owned(PyTuple_Pack(2, PyTuple_GET_ITEM(headers.ptr(), 2 * i),
                                     PyTuple_GET_ITEM(headers.ptr(), 2 * i + 1)));
        } else {
            key = py::reinterpret_steal<py::object>(PyIter_Next(pairs.ptr()));
            if (!key && PyErr_Occurred()) throw py::error_already_set();
            if (!key) break;
            key = owned(PySequence_Tuple(key.ptr()));
            if (PyTuple_GET_SIZE(key.ptr()) != 2 || i == count)
                throw py::value_error("headers must be pairs that stay as they are");
        }
        PyObject* const* pair = &PyTuple_GET_ITEM(key.ptr(), 0);
        const bool text = PyUnicode_CheckExact(pair[1]);
        py::object encoded;  // ((name, value), lower-case name)
        if (text) encoded = py::reinterpret_borrow<py::object>(PyDict_GetItemWithError(response_headers.known, key.ptr()));
        if (!encoded && !PyErr_Occurred())
            encoded = py::reinterpret_steal<py::object>(
                PyObject_Vectorcall(text ? response_headers.cached : response_headers.encode, pair, 2, nullptr));
        if (!encoded) throw py::error_already_set();
        PyObject* sent = PyTuple_GET_ITEM(encoded.ptr(), 0);
        PyObject* lower = PyTuple_GET_ITEM(encoded.ptr(), 1);
        PyObject* value = PyTuple_GET_ITEM(sent, 1);
        if (std::string_view(PyBytes_AS_STRING(lower), PyBytes_GET_SIZE(lower)) == "content-length") {
            out.lengths.append(py::handle(value));
            continue;
        }
        bytes += PyBytes_GET_SIZE(lower) + PyBytes_GET_SIZE(value) + 4;
        if (used == 128 || bytes > 8192) throw py::value_error("response headers exceed the native limit");
        PyTuple_SET_ITEM(out.pairs.ptr(), used++, Py_NewRef(sent));
    }
    if (used < count) {
        PyObject* pairs = out.pairs.release().ptr();
        if (_PyTuple_Resize(&pairs, used) < 0) throw py::error_already_set();
        out.pairs = py::reinterpret_steal<py::object>(pairs);
    }
    return out;
}

// encode_headers(response, has_body): the above, for _BufferedExchange.
PyObject* encoded_headers(PyObject*, PyObject* const* args, Py_ssize_t count) {
    if (count != 2 || !response_headers.header
            || (Py_TYPE(args[0]) != sanic.http_response && Py_TYPE(args[0]) != sanic.json_response)) {
        PyErr_SetString(PyExc_TypeError, "encode_headers(HTTPResponse or JSONResponse, has_body)");
        return nullptr;
    }
    return guarded([&] {
        auto encoded = encode_headers(args[0], args[1] == Py_True);
        return py::object(py::make_tuple(std::move(encoded.pairs), std::move(encoded.lengths)));
    });
}

PyObject* extra_of(PyObject* route) {
    return route && PyObject_TypeCheck(route, sanic.route) ? slot(route, sanic.extra) : nullptr;
}

// Whether answers name the CORS policy of their route: _cors_codes in host.py.
bool cors_codes = false;

// The policy that _with_cors names for a request; -1 when only it can say.
int cors_code(PyObject* request) {
    auto* route = slot(request, sanic.r.route);
    if (route == Py_None) return 0;
    static PyObject* const name = PyUnicode_InternFromString("cors_code");
    auto* extra = extra_of(route);
    auto code = py::reinterpret_steal<py::object>(extra ? PyObject_GetAttr(extra, name) : nullptr);
    const long value = code && PyLong_CheckExact(code.ptr()) ? PyLong_AsLong(code.ptr()) : -1;
    PyErr_Clear();
    return value < 0 || value > INT_MAX >> 8 ? -1 : static_cast<int>(value);
}

// The first of a collection of middleware that is called, by its position, or -1 for
// none: not those that need something (the name in their slot `needs`) that `finds`
// does not find. When it cannot be told here, the one where it cannot: the Python
// path then asks, and raises where it raises.
// Everything is held: Python code that runs meanwhile can replace it.
template <typename Finds>
Py_ssize_t first_called(PyObject* collection, Py_ssize_t needs, const Finds& finds) {
    const auto middleware = py::reinterpret_borrow<py::object>(collection);
    const Py_ssize_t count = PySequence_Size(middleware.ptr());
    for (Py_ssize_t i = 0; i < count; ++i) {
        auto item = py::reinterpret_steal<py::object>(PySequence_GetItem(middleware.ptr(), i));
        const auto name = py::reinterpret_borrow<py::object>(
            item && Py_TYPE(item.ptr()) == sanic.middleware ? slot(item.ptr(), needs) : nullptr);
        if (name && !name.is_none() && !finds(name.ptr())) continue;
        PyErr_Clear();
        return i;
    }
    if (count >= 0) return -1;
    PyErr_Clear();
    return 0;
}

// Whether a request's context has a name, or may have it: Middleware.finds_ctx(),
// which takes 2000 instructions to ask.
bool finds_ctx(PyObject* ctx, PyObject* name) {
    if (ctx == Py_None) return false;
    if (!ctx || !PyObject_TypeCheck(ctx, sanic.plain_context)) return true;
    auto names = py::reinterpret_steal<py::object>(PyObject_GenericGetDict(ctx, nullptr));
    const int found = names ? PyDict_Contains(names.ptr(), name) : -1;
    if (found < 0) PyErr_Clear();
    return found != 0;
}

// Whether response middleware may run for a request: (request.route and
// request.route.extra.response_middleware) or app.response_middleware. Also when
// it cannot be told here.
bool has_response_middleware(PyObject* request) {
    static PyObject* const name = PyUnicode_InternFromString("response_middleware");
    const auto app = py::reinterpret_borrow<py::object>(slot(request, sanic.r.app));
    auto* route = slot(request, sanic.r.route);
    if (!route || !app || !PyObject_TypeCheck(app.ptr(), sanic.app)) return true;
    const auto ctx = py::reinterpret_borrow<py::object>(slot(request, sanic.r.ctx));
    const auto finds = [&ctx](PyObject* needed) { return finds_ctx(ctx.ptr(), needed); };
    if (route != Py_None) {
        auto* extra = extra_of(route);
        auto own = py::reinterpret_steal<py::object>(extra && name ? PyObject_GetAttr(extra, name) : nullptr);
        const int some = own ? PyObject_IsTrue(own.ptr()) : -1;
        if (some < 0) PyErr_Clear();
        if (some) return some < 0 || first_called(own.ptr(), sanic.needs_ctx, finds) >= 0;
    }
    return first_called(slot(app.ptr(), sanic.response_middleware), sanic.needs_ctx, finds) >= 0;
}

// CredentialGuard(handler, check, table_of, admits, refuse): the callable that
// credential_guard() (oldman_server.credentials) returns, called as `handler` is. It calls
// handler(...) for a request whose credentials are known, refuse(request) for one that has
// none, and check(...) for every other, and whenever it cannot be told here.
struct CredentialGuard {
    PyObject_HEAD
    PyObject *handler, *check, *table_of, *admits, *refuse, *dict;
    // app.known_credentials when last asked, and table_of(it), checked: (((header, (((value,
    // ((name, object), ...)), ...), remembered)), ...), names, complete), or None. The former
    // is held, so that what replaces it cannot have its address. `remembered` is a dict that
    // KnownCredentials.remember() changes: {value: (number, until, values, ((name, object), ...))}.
    PyObject *source, *table;
    // Whether `admits` said yes for remembered values: number << 1 | yes, at number % kVerdicts.
    // No two calls of remember() in a process have the same number. Made when first needed.
    static constexpr size_t kVerdicts = 1024;
    uint64_t* verdicts;
    vectorcallfunc call;
};

std::string_view view_of(PyObject* bytes) {
    return {PyBytes_AS_STRING(bytes), static_cast<size_t>(PyBytes_GET_SIZE(bytes))};
}

// A tuple of pairs whose items are what `first` and `second` say.
template <typename First, typename Second>
bool pairs(PyObject* value, const First& first, const Second& second) {
    if (!PyTuple_CheckExact(value)) return false;
    for (Py_ssize_t i = 0; i < PyTuple_GET_SIZE(value); ++i) {
        PyObject* pair = PyTuple_GET_ITEM(value, i);
        if (!PyTuple_CheckExact(pair) || PyTuple_GET_SIZE(pair) != 2 || !first(PyTuple_GET_ITEM(pair, 0))
                || !second(PyTuple_GET_ITEM(pair, 1)))
            return false;
    }
    return true;
}

// The table of app.known_credentials: the one kept, or table_of(source), kept from now on.
// Python code that runs meanwhile may assign another; this request goes by `source`.
py::object known_table(CredentialGuard* self, PyObject* source) {
    if (source == self->source) return py::reinterpret_borrow<py::object>(self->table);
    const auto held = py::reinterpret_borrow<py::object>(source);
    auto table = py::reinterpret_steal<py::object>(PyObject_CallOneArg(self->table_of, source));
    if (!table) throw py::error_already_set();
    const auto any = [](PyObject*) { return true; };
    const auto bytes = [](PyObject* value) { return PyBytes_CheckExact(value) != 0; };
    const auto written = [&](PyObject* value) { return pairs(value, any, any); };
    const auto known = [&](PyObject* value) {
        return PyTuple_CheckExact(value) && PyTuple_GET_SIZE(value) == 2
            && pairs(PyTuple_GET_ITEM(value, 0), bytes, written) && PyDict_Check(PyTuple_GET_ITEM(value, 1));
    };
    if (!table.is_none() && (!PyTuple_CheckExact(table.ptr()) || PyTuple_GET_SIZE(table.ptr()) != 3
            || !pairs(PyTuple_GET_ITEM(table.ptr(), 0), bytes, known)
            || !PyTuple_CheckExact(PyTuple_GET_ITEM(table.ptr(), 1))))
        throw py::type_error("CredentialGuard: not a table of credentials");
    // Both, before what they were is released: that can run Python code too.
    const auto source_before = py::reinterpret_steal<py::object>(std::exchange(self->source, Py_NewRef(source)));
    const auto table_before = py::reinterpret_steal<py::object>(std::exchange(self->table, Py_NewRef(table.ptr())));
    return table;
}

// In the same time wherever they differ, as hmac.compare_digest() (which takes 700
// instructions): only the length can be told from it.
bool same_secret(std::string_view a, std::string_view b) {
    if (a.size() != b.size()) return false;
    volatile uint64_t difference = 0;
    size_t i = 0;
    for (; i + 8 <= a.size(); i += 8) {
        uint64_t x, y;
        std::memcpy(&x, a.data() + i, 8);
        std::memcpy(&y, b.data() + i, 8);
        difference = difference | (x ^ y);
    }
    for (; i < a.size(); ++i) difference = difference | static_cast<unsigned char>(a[i] ^ b[i]);
    return !difference;
}

// What to set on request.ctx for a value that KnownCredentials.remember() was given, if it is
// not over and this view admits it; else null. Python finds it, by a hash whose key is random
// for each process: the time tells nothing of a value that is not the same to the last bit of
// the hash. Only what a check has found good is there, so no request makes the search longer.
py::object remembered_caller(CredentialGuard* self, PyObject* remembered, std::string_view value) {
    if (!PyDict_GET_SIZE(remembered)) return {};
    const auto key = py::reinterpret_steal<py::object>(
        PyBytes_FromStringAndSize(value.data(), static_cast<Py_ssize_t>(value.size())));
    // Held: `admits` may forget it.
    const auto found = py::reinterpret_borrow<py::object>(
        key ? PyDict_GetItemWithError(remembered, key.ptr()) : nullptr);
    if (!found) {
        if (PyErr_Occurred()) throw py::error_already_set();
        return {};
    }
    const auto any = [](PyObject*) { return true; };
    if (!PyTuple_CheckExact(found.ptr()) || PyTuple_GET_SIZE(found.ptr()) != 4
            || !PyLong_CheckExact(PyTuple_GET_ITEM(found.ptr(), 0)) || !PyFloat_CheckExact(PyTuple_GET_ITEM(found.ptr(), 1))
            || !pairs(PyTuple_GET_ITEM(found.ptr(), 3), any, any))
        throw py::type_error("CredentialGuard: not what remember() keeps");
    const uint64_t number = PyLong_AsUnsignedLongLong(PyTuple_GET_ITEM(found.ptr(), 0));
    if (PyErr_Occurred()) throw py::error_already_set();
    const double until = PyFloat_AS_DOUBLE(PyTuple_GET_ITEM(found.ptr(), 1));
    // The clock of time.monotonic().
    if (!(std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count() < until))
        return {};
    if (!self->verdicts)
        self->verdicts = static_cast<uint64_t*>(PyMem_Calloc(CredentialGuard::kVerdicts, sizeof(uint64_t)));
    if (!self->verdicts) throw std::bad_alloc();
    uint64_t& verdict = self->verdicts[number % CredentialGuard::kVerdicts];
    if (verdict >> 1 != number) {
        const auto admitted = py::reinterpret_steal<py::object>(
            PyObject_CallOneArg(self->admits, PyTuple_GET_ITEM(found.ptr(), 2)));
        const int yes = admitted ? PyObject_IsTrue(admitted.ptr()) : -1;
        if (yes < 0) throw py::error_already_set();
        verdict = number << 1 | static_cast<uint64_t>(yes);
    }
    return verdict & 1 ? py::reinterpret_borrow<py::object>(PyTuple_GET_ITEM(found.ptr(), 3)) : py::object();
}

// The caller of a request by a table: what to set on request.ctx, ((name, object), ...), when
// the credentials are known; None when there are none; null when the check is to say.
py::object caller_of(CredentialGuard* self, PyObject* request, PyObject* table) {
    const auto ctx = py::reinterpret_borrow<py::object>(slot(request, sanic.r.ctx));
    PyObject* names = PyTuple_GET_ITEM(table, 1);
    if (!ctx || (!ctx.is_none() && !PyObject_TypeCheck(ctx.ptr(), sanic.plain_context))) return {};
    for (Py_ssize_t i = 0; i < PyTuple_GET_SIZE(names); ++i)
        if (finds_ctx(ctx.ptr(), PyTuple_GET_ITEM(names, i))) return {};
    const auto* sent = headers_sent(request);
    if (!sent) return {};
    PyObject* listed = PyTuple_GET_ITEM(table, 0);
    PyObject* known = nullptr;
    std::string_view value;
    for (const auto& [name, content] : sent->headers)
        for (Py_ssize_t i = 0; i < PyTuple_GET_SIZE(listed); ++i) {
            PyObject* header = PyTuple_GET_ITEM(listed, i);
            if (!probe::http1::iequals(name, view_of(PyTuple_GET_ITEM(header, 0)))) continue;
            if (known) return {};  // twice, or two of them
            known = PyTuple_GET_ITEM(header, 1);
            value = content;
        }
    if (!known) return py::reinterpret_borrow<py::object>(PyTuple_GET_ITEM(table, 2) == Py_True ? Py_None : nullptr);
    PyObject* values = PyTuple_GET_ITEM(known, 0);
    PyObject* caller = nullptr;
    for (Py_ssize_t i = 0; i < PyTuple_GET_SIZE(values); ++i) {
        PyObject* one = PyTuple_GET_ITEM(values, i);
        if (same_secret(value, view_of(PyTuple_GET_ITEM(one, 0)))) caller = PyTuple_GET_ITEM(one, 1);
    }
    if (caller) return py::reinterpret_borrow<py::object>(caller);
    return remembered_caller(self, PyTuple_GET_ITEM(known, 1), value);
}

// Sets ((name, object), ...) on request.ctx.
void write_context(PyObject* request, PyObject* values) {
    py::object ctx;
    if (slot(request, sanic.r.ctx) == Py_None && Py_IS_TYPE(request, sanic.request)) {
        ctx = py::reinterpret_steal<py::object>(PyObject_CallNoArgs(reinterpret_cast<PyObject*>(sanic.plain_context)));
        if (ctx) replace(request, sanic.r.ctx, ctx.ptr());
    } else {  // a class of the application's may make another
        static PyObject* const name = PyUnicode_InternFromString("ctx");
        ctx = py::reinterpret_steal<py::object>(PyObject_GetAttr(request, name));
    }
    if (!ctx) throw py::error_already_set();
    for (Py_ssize_t i = 0; i < PyTuple_GET_SIZE(values); ++i) {
        PyObject* one = PyTuple_GET_ITEM(values, i);
        if (PyObject_SetAttr(ctx.ptr(), PyTuple_GET_ITEM(one, 0), PyTuple_GET_ITEM(one, 1)) < 0)
            throw py::error_already_set();
    }
}

PyObject* credential_guard_call(PyObject* object, PyObject* const* args, size_t count, PyObject* keywords) {
    auto* self = reinterpret_cast<CredentialGuard*>(object);
    return guarded([&] {
        // A function's first argument, a method's second. (No type: no native host runs.)
        PyObject* request = nullptr;
        for (Py_ssize_t i = 0; sanic.request && !request && i < 2 && i < PyVectorcall_NARGS(count); ++i)
            if (PyObject_TypeCheck(args[i], sanic.request)) request = args[i];
        PyObject* app = request ? slot(request, sanic.r.app) : nullptr;
        PyObject* source = app && PyObject_TypeCheck(app, sanic.app) ? slot(app, sanic.known_credentials) : nullptr;
        PyObject* called = self->check;
        if (source && source != Py_None) {
            const auto table = known_table(self, source);
            const auto caller = table.is_none() ? py::object() : caller_of(self, request, table.ptr());
            if (caller.is_none())
                return py::reinterpret_steal<py::object>(PyObject_CallOneArg(self->refuse, request));
            if (caller) {
                write_context(request, caller.ptr());
                called = self->handler;
            }
        }
        return py::reinterpret_steal<py::object>(PyObject_Vectorcall(called, args, count, keywords));
    });
}

PyObject* credential_guard_new(PyTypeObject* type, PyObject* args, PyObject* keywords) {
    PyObject* given[5];
    if (keywords
            || !PyArg_ParseTuple(args, "OOOOO:CredentialGuard", &given[0], &given[1], &given[2], &given[3], &given[4])) {
        if (keywords) PyErr_SetString(PyExc_TypeError, "CredentialGuard() takes no keyword arguments");
        return nullptr;
    }
    for (int i = 0; i < 5; ++i)
        if (!PyCallable_Check(given[i]))
            return PyErr_Format(PyExc_TypeError, "CredentialGuard() takes functions, not %R", given[i]);
    auto* self = reinterpret_cast<CredentialGuard*>(type->tp_alloc(type, 0));
    if (!self) return nullptr;
    self->handler = Py_NewRef(given[0]);
    self->check = Py_NewRef(given[1]);
    self->table_of = Py_NewRef(given[2]);
    self->admits = Py_NewRef(given[3]);
    self->refuse = Py_NewRef(given[4]);
    self->call = credential_guard_call;
    return reinterpret_cast<PyObject*>(self);
}

int credential_guard_traverse(PyObject* object, visitproc visit, void* arg) {
    auto* self = reinterpret_cast<CredentialGuard*>(object);
    Py_VISIT(Py_TYPE(object));
    for (auto* held : {self->handler, self->check, self->table_of, self->admits, self->refuse, self->dict,
                       self->source, self->table})
        Py_VISIT(held);
    return 0;
}

int credential_guard_clear(PyObject* object) {
    auto* self = reinterpret_cast<CredentialGuard*>(object);
    for (auto** held : {&self->handler, &self->check, &self->table_of, &self->admits, &self->refuse, &self->dict,
                        &self->source, &self->table})
        Py_CLEAR(*held);
    return 0;
}

void credential_guard_dealloc(PyObject* object) {
    auto* type = Py_TYPE(object);
    PyObject_GC_UnTrack(object);
    credential_guard_clear(object);
    PyMem_Free(reinterpret_cast<CredentialGuard*>(object)->verdicts);
    type->tp_free(object);
    Py_DECREF(type);
}

// The type, which does as a function does: bound as a method where a class has it, copied
// as itself and pickled by its name.
void add_credential_guard(py::module_& m) {
    static std::string name = py::str(m.attr("__name__")).cast<std::string>() + ".CredentialGuard";
    static PyMethodDef methods[] = {
        {"__reduce__", [](PyObject* self, PyObject*) {
             PyObject* name = PyObject_GetAttrString(self, "__qualname__");
             if (name || !PyErr_ExceptionMatches(PyExc_AttributeError)) return name;
             PyErr_Clear();  // the check has none: it can still be copied
             return PyObject_Repr(self);
         }, METH_NOARGS, nullptr},
        {nullptr, nullptr, 0, nullptr},
    };
    static PyMemberDef members[] = {
        {"__dictoffset__", Py_T_PYSSIZET, offsetof(CredentialGuard, dict), Py_READONLY, nullptr},
        {"__vectorcalloffset__", Py_T_PYSSIZET, offsetof(CredentialGuard, call), Py_READONLY, nullptr},
        {nullptr, 0, 0, 0, nullptr},
    };
    static PyGetSetDef attributes[] = {
        {"__dict__", PyObject_GenericGetDict, nullptr, nullptr, nullptr},
        {nullptr, nullptr, nullptr, nullptr, nullptr},
    };
    static constexpr descrgetfunc bind = [](PyObject* self, PyObject* instance, PyObject*) {
        return instance && instance != Py_None ? PyMethod_New(self, instance) : Py_NewRef(self);
    };
    static PyType_Slot slots[] = {
        {Py_tp_new, reinterpret_cast<void*>(credential_guard_new)},
        {Py_tp_dealloc, reinterpret_cast<void*>(credential_guard_dealloc)},
        {Py_tp_traverse, reinterpret_cast<void*>(credential_guard_traverse)},
        {Py_tp_clear, reinterpret_cast<void*>(credential_guard_clear)},
        {Py_tp_call, reinterpret_cast<void*>(PyVectorcall_Call)},
        {Py_tp_descr_get, reinterpret_cast<void*>(bind)},
        {Py_tp_methods, methods},
        {Py_tp_members, members},
        {Py_tp_getset, attributes},
        {0, nullptr},
    };
    static PyType_Spec spec = {name.c_str(), static_cast<int>(sizeof(CredentialGuard)), 0,
                               Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC | Py_TPFLAGS_HAVE_VECTORCALL, slots};
    auto type = py::reinterpret_steal<py::object>(PyType_FromSpec(&spec));
    if (!type) throw py::error_already_set();
    m.add_object("CredentialGuard", type);
}

// request.sanic_calls(request, middleware): those of these request middleware that are
// left to go through, the ones before the first that is called being skipped. That one
// is its function where its cookie was found here, so that it is not looked for again.
// What Middleware.finds_cookie() says, while nobody has changed the headers or read the
// cookies, which may have been changed since: those after the first are asked by it.
PyObject* request_sanic_calls(PyObject* self, PyObject* const* args, Py_ssize_t nargs) {
    if (nargs != 2 || !sanic.request || !PyObject_TypeCheck(args[0], sanic.request)) {
        PyErr_SetString(PyExc_TypeError, "sanic_calls(request, middleware)");
        return nullptr;
    }
    const bool as_sent = headers_sent(args[0]) == &request_of(self)
        && slot(args[0], sanic.r.parsed_cookies) == Py_None;
    bool found = false;
    const auto first = first_called(args[1], sanic.needs_cookie, [&](PyObject* needed) {
        if (!as_sent || !PyUnicode_Check(needed) || !PyUnicode_IS_ASCII(needed)) return true;
        const auto name = ascii_view(needed);
        static PyObject* const header = PyUnicode_InternFromString("cookie");
        const auto cookies = request_of(self).find_header(header);  // the first, as get_cookies()
        return found = cookies && cookies->find(name) != std::string_view::npos;
    });
    if (first < 0) return PyTuple_New(0);
    if (!first && !found) return Py_NewRef(args[1]);
    const Py_ssize_t size = PySequence_Size(args[1]), count = std::max<Py_ssize_t>(size - first, 0);
    auto left = py::reinterpret_steal<py::object>(size < 0 ? nullptr : PyTuple_New(count));
    for (Py_ssize_t i = 0; left && i < count; ++i) {
        PyObject* item = PySequence_GetItem(args[1], first + i);
        if (!item) return nullptr;
        if (PyObject* func = !i && found && Py_IS_TYPE(item, sanic.middleware) ? slot(item, sanic.func) : nullptr;
                func && !Py_IS_TYPE(func, sanic.middleware))
            Py_SETREF(item, Py_NewRef(func));
        PyTuple_SET_ITEM(left.ptr(), i, item);
    }
    return left.release().ptr();
}

// request.sanic_finish(request, exchange, response, engine=None): the flat path's
// Request.respond(response) followed by send(end_stream=True), for the case
// _BufferedExchange.complete takes at once (a plain response, its headers as
// they were given or a Header, a bytes body within max_body, a status with a
// body): the state both leave, and 1; with the Engine set_application_state
// named, the request also settled there (its answer queued) and Request._current
// reset with `token`, and 2. 0 for anything else, and when response middleware is
// to run (the Python path then runs, and raises where it raises): nothing has
// changed, except that the content type can be among the response's headers
// already, where the Python path puts it too.
//
// request.sanic_send(...), with the same arguments and results: the send alone,
// after Request.respond(response) and the response middleware.
template <bool responded>
PyObject* request_sanic_finish(PyObject* self, PyObject* const* args, Py_ssize_t nargs) {
    if (nargs < 3 || nargs > 5) {
        PyErr_SetString(PyExc_TypeError,
                        "sanic_finish or sanic_send(request, exchange, response, engine=None, token=None)");
        return nullptr;
    }
    if (!sanic.http_response) {
        PyErr_SetString(PyExc_RuntimeError, "set_sanic_types() was not called");
        return nullptr;
    }
    PyObject* q = args[0];
    PyObject* x = args[1];
    PyObject* response = args[2];
    const auto& o = sanic.r;
    const auto& e = sanic.x;
    PyObject* const declined = sanic.zero;
    // Request.respond's checks and _BufferedExchange.complete's.
    if (!PyObject_TypeCheck(q, sanic.request) || Py_TYPE(x) != sanic.exchange
            || slot(q, o.responded) != (responded ? Py_True : Py_False) || slot(q, o.stream) != x
            || slot(x, e.response) != (responded ? response : Py_None) || slot(x, e.stage) != sanic.stage_handler
            || slot(x, e.streaming) != Py_None || slot(x, e.result) != Py_None || slot(x, e.failure) != Py_None)
        return Py_NewRef(declined);
    const bool plain = Py_TYPE(response) == sanic.http_response;
    if (!plain && Py_TYPE(response) != sanic.json_response) return Py_NewRef(declined);
    if (responded ? slot(response, sanic.h.stream) != x : has_response_middleware(q)) return Py_NewRef(declined);
    PyObject* values[] = {slot(response, plain ? sanic.h.body : sanic.j.body), slot(response, sanic.h.status),
                          slot(response, sanic.h.content_type), slot(response, sanic.h.headers)};
    for (auto* value : values)
        if (!value) return Py_NewRef(declined);  // unassigned: the Python path raises
    auto body = py::reinterpret_borrow<py::object>(values[0]);
    auto status = py::reinterpret_borrow<py::object>(values[1]);
    auto content_type = py::reinterpret_borrow<py::object>(values[2]);
    auto headers = py::reinterpret_borrow<py::object>(values[3]);
    const bool given = !headers.is_none();
    if (given ? !PyTuple_CheckExact(headers.ptr()) && Py_TYPE(headers.ptr()) != response_headers.header
              : content_type.is_none())
        return Py_NewRef(declined);
    if (!PyBytes_CheckExact(body.ptr()) || !PyLong_CheckExact(status.ptr())) return Py_NewRef(declined);
    PyObject* max_body = slot(x, e.max_body);
    if (!PyLong_CheckExact(max_body)) return Py_NewRef(declined);
    int overflow = 0;
    const long long limit = PyLong_AsLongLongAndOverflow(max_body, &overflow);
    if (overflow < 0 || (overflow == 0 && PyBytes_GET_SIZE(body.ptr()) > limit)) return Py_NewRef(declined);
    const long code = PyLong_AsLongAndOverflow(status.ptr(), &overflow);
    if (overflow || code < 200 || code == 204 || code == 304) return Py_NewRef(declined);
    const bool settles = nargs > 3 && args[3] != Py_None && args[3] == application.engine;
    const int cors = settles && cors_codes ? cors_code(q) : 0;
    if (cors < 0) return Py_NewRef(declined);
    // (the response's headers, the sent pairs), as _sent_content_type(
    // response.content_type) gives them for a response without headers.
    py::object entry;
    bool kept = false;
    if (given) {
        // Another encoder may have taken the place of the one in host.py.
        static PyObject* const name = PyUnicode_InternFromString("_encode_headers");
        auto encoder = py::reinterpret_steal<py::object>(
            PyObject_GetAttr(reinterpret_cast<PyObject*>(sanic.exchange), name));
        if (encoder.ptr() != response_headers.encode_headers) {
            PyErr_Clear();
            return Py_NewRef(declined);
        }
        try {
            auto encoded = encode_headers(response, true);
            // The length that the response to a HEAD request was given is sent.
            if (PyList_GET_SIZE(encoded.lengths.ptr()) && request_of(self).method == "HEAD")
                return Py_NewRef(declined);
            entry = py::make_tuple(py::handle(slot(response, sanic.h.headers)), std::move(encoded.pairs));
        } catch (...) {  // raised again by the Python path, which encodes them once more
            PyErr_Clear();
            return Py_NewRef(declined);
        }
    } else if (PyUnicode_CheckExact(content_type.ptr())) {
        PyObject* cached = PyDict_GetItemWithError(sanic.sent_types, content_type.ptr());
        if (!cached && PyErr_Occurred()) return nullptr;
        if (cached) entry = py::reinterpret_borrow<py::object>(cached), kept = true;
    }
    if (!entry) {
        entry = py::reinterpret_steal<py::object>(PyObject_CallOneArg(sanic.sent_content_type, content_type.ptr()));
        if (!entry) {
            PyErr_Clear();  // raised again by the Python path
            return Py_NewRef(declined);
        }
    }
    if (!PyTuple_CheckExact(entry.ptr()) || PyTuple_GET_SIZE(entry.ptr()) != 2) {
        PyErr_SetString(PyExc_TypeError, "_sent_content_type must return a pair");
        return nullptr;
    }
    PyObject* result = PyTuple_Pack(3, status.ptr(), body.ptr(), PyTuple_GET_ITEM(entry.ptr(), 1));
    if (!result) return nullptr;
    PyObject* sent = PyTuple_GET_ITEM(entry.ptr(), 0);
    replace(response, sanic.h.headers, sent);
    replace(response, sanic.h.stream, x);
    replace(x, e.response, response);
    replace(q, o.responded, Py_True);
    Py_SETREF(*reinterpret_cast<PyObject**>(reinterpret_cast<char*>(x) + e.result), result);
    replace(x, e.stage, sanic.stage_idle);
    if (!settles) return Py_NewRef(sanic.one);
    const Request& r = request_of(self);
    auto id = py::reinterpret_steal<py::object>(PyLong_FromUnsignedLongLong(r.id));
    auto shard = py::reinterpret_steal<py::object>(PyLong_FromUnsignedLong(r.shard));
    if (!id || !shard
            || settle(reinterpret_cast<RequestObject*>(self)->slot, id.ptr(), shard.ptr(), status.ptr(), body.ptr(),
                      PyTuple_GET_ITEM(result, 2), kept, static_cast<unsigned>(cors)) < 0)
        return nullptr;
    if (nargs == 5 && args[4] != Py_None && PyContextVar_Reset(sanic.current, args[4]) < 0) return nullptr;
    return Py_NewRef(sanic.two);
}

// The slots both responses share.
PyObject* new_response(PyTypeObject* type, PyObject* status, PyObject* content_type, PyObject* headers) {
    const int given = PyObject_IsTrue(headers);
    if (given < 0) return nullptr;
    auto kept = py::reinterpret_steal<py::object>(given ? keep_headers(nullptr, headers) : Py_NewRef(Py_None));
    PyObject* response = kept ? type->tp_alloc(type, 0) : nullptr;
    if (!response) return nullptr;
    fill(response, sanic.h.stream, Py_None);
    fill(response, sanic.h.content_type, content_type);
    fill(response, sanic.h.status, status);
    fill(response, sanic.h.headers, kept.ptr());
    fill(response, sanic.h.cookies, Py_None);
    return response;
}

// plain_response(body, status, content_type, headers): HTTPResponse(body, status,
// headers, content_type) for a str or bytes body, as its __init__ leaves it.
PyObject* plain_response(PyObject*, PyObject* const* args, Py_ssize_t nargs) {
    if (nargs != 4 || !sanic.http_response) {
        PyErr_SetString(PyExc_TypeError, "plain_response(body, status, content_type, headers)");
        return nullptr;
    }
    auto body = py::reinterpret_steal<py::object>(PyBytes_CheckExact(args[0]) ? Py_NewRef(args[0])
                                                                            : probe::utf8::encode(args[0]));
    PyObject* response = body ? new_response(sanic.http_response, args[1], args[2], args[3]) : nullptr;
    if (response) fill(response, sanic.h.body, body.ptr());
    return response;
}

// json_response(value, encoded, status, content_type, headers=None): JSONResponse(
// value, status, headers, content_type), whose default encoder returned `encoded`.
// (oldman-sanic calls it too, without headers.)
PyObject* json_response(PyObject*, PyObject* const* args, Py_ssize_t nargs) {
    if (nargs < 4 || nargs > 5 || !sanic.json_response || !PyBytes_CheckExact(args[1])) {
        PyErr_SetString(PyExc_TypeError, "json_response(value, encoded, status, content_type, headers=None)");
        return nullptr;
    }
    auto kwargs = py::reinterpret_steal<py::object>(PyDict_New());
    PyObject* const headers = nargs == 5 ? args[4] : Py_None;
    PyObject* response = kwargs ? new_response(sanic.json_response, args[2], args[3], headers) : nullptr;
    if (!response) return nullptr;
    fill(response, sanic.j.initialized, Py_True);
    fill(response, sanic.j.manually_set, Py_False);
    fill(response, sanic.j.use_dumps, sanic.json_dumps);
    fill(response, sanic.j.use_dumps_kwargs, kwargs.ptr());
    fill(response, sanic.j.raw_body, args[0]);
    fill(response, sanic.j.body, args[1]);
    return response;
}

// encode_text(text): str.encode(text)
PyObject* encode_text(PyObject*, PyObject* text) { return probe::utf8::encode(text); }

PyMethodDef response_functions[] = {
    {"encode_text", encode_text, METH_O, nullptr},
    {"plain_response", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(plain_response)), METH_FASTCALL,
     nullptr},
    {"json_response", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(json_response)), METH_FASTCALL,
     nullptr},
    {"keep_headers", keep_headers, METH_O, nullptr},
    {"encode_headers", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(encoded_headers)), METH_FASTCALL,
     nullptr},
    {nullptr, nullptr, 0, nullptr},
};

PyMethodDef request_methods[] = {
    {"answer", request_answer, METH_O, nullptr},
    {"sanic_send", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(request_sanic_finish<true>)),
     METH_FASTCALL, nullptr},
    {"sanic_finish", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(request_sanic_finish<false>)),
     METH_FASTCALL, nullptr},
    {"sanic_calls", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(request_sanic_calls)),
     METH_FASTCALL, nullptr},
    {"sanic_prepare", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(request_sanic_prepare)),
     METH_FASTCALL, nullptr},
    {"sanic_headers", request_call<[](const Request& r) { return r.sanic_headers(); }>, METH_NOARGS, nullptr},
    {"sanic_header", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(
         request_lookup<[](const Request& r, PyObject* name, py::object fallback) {
             return r.sanic_header(name, std::move(fallback));
         }>)), lookup_flags, nullptr},
    {"sanic_header_all", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(request_header_all)),
     lookup_flags, nullptr},
    {"header", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(
         request_lookup<[](const Request& r, PyObject* name, py::object fallback) {
             return r.header(name, std::move(fallback));
         }>)), lookup_flags, nullptr},
    {"header_bytes", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(
         request_lookup<[](const Request& r, PyObject* name, py::object fallback) {
             return r.header_bytes(name, std::move(fallback));
         }>)), lookup_flags, nullptr},
    {"validate_sanic_request", request_call<[](const Request& r) {
         r.validate_sanic_request();
         return py::none();
     }>, METH_NOARGS, nullptr},
    {"sanic_request", [](PyObject* self, PyObject*) {
         return guarded([self] { return request_of(self).sanic_request(body_of(self)); });
     }, METH_NOARGS, nullptr},
    {nullptr, nullptr, 0, nullptr},
};

// The type, named in the extension's module (kept for the process's life).
void add_request_type(py::module_& m) {
    static std::string name = py::str(m.attr("__name__")).cast<std::string>() + ".ApplicationRequest";
    static PyType_Slot slots[] = {
        {Py_tp_new, reinterpret_cast<void*>(request_new)},
        {Py_tp_dealloc, reinterpret_cast<void*>(request_dealloc)},
        {Py_tp_getset, request_attributes},
        {Py_tp_methods, request_methods},
        {0, nullptr},
    };
    static PyType_Spec spec = {name.c_str(), static_cast<int>(sizeof(RequestObject)), 0, Py_TPFLAGS_DEFAULT,
                               slots};
    auto* type = PyType_FromSpec(&spec);
    if (!type) throw py::error_already_set();
    request_type = reinterpret_cast<PyTypeObject*>(type);
    m.add_object("ApplicationRequest", py::reinterpret_borrow<py::object>(type));
}

// Routes (native/routes.hh), and the functions above.
void add_framework_types(py::module_& m) {
    static std::string name = py::str(m.attr("__name__")).cast<std::string>() + ".Routes";
    auto routes = py::reinterpret_steal<py::object>(probe::routes::make_type(name.c_str()));
    if (!routes || PyModule_AddFunctions(m.ptr(), response_functions) < 0) throw py::error_already_set();
    m.add_object("Routes", routes);
}

uint64_t response_id(py::handle value) {
    if (!PyLong_CheckExact(value.ptr())) throw py::type_error("HTTP response id must be int");
    const auto result = PyLong_AsUnsignedLongLong(value.ptr());
    if (PyErr_Occurred()) throw py::error_already_set();
    return result;
}

unsigned response_shard(py::handle value) {
    if (!PyLong_CheckExact(value.ptr())) throw py::type_error("HTTP response shard must be int");
    const auto result = PyLong_AsUnsignedLong(value.ptr());
    if (PyErr_Occurred()) throw py::error_already_set();
    if (result > std::numeric_limits<unsigned>::max())
        throw py::value_error("HTTP response shard is out of range");
    return static_cast<unsigned>(result);
}

bool copy_latin1(PyObject* value, std::string& out) {
    const auto length = PyUnicode_GET_LENGTH(value);
    const auto kind = PyUnicode_KIND(value);
    const auto* data = PyUnicode_DATA(value);
    if (kind == PyUnicode_1BYTE_KIND) {
        out.assign(static_cast<const char*>(data), static_cast<size_t>(length));
        return true;
    }
    // Size has already been bounded. Inspect non-Latin-1 data without allocating
    // an intermediate Python bytes value or catching allocation/system failures.
    for (Py_ssize_t i = 0; i < length; ++i)
        if (PyUnicode_READ(kind, data, i) > 255) return false;
    out.resize(static_cast<size_t>(length));
    for (Py_ssize_t i = 0; i < length; ++i)
        out[i] = static_cast<char>(PyUnicode_READ(kind, data, i));
    return true;
}

// Writes the decision only when every field is valid, so a caller's invalid
// branch still holds its empty 500. upgrade: a 101 may start a tunnel.
bool checked_http_response_fields(PyObject* status, PyObject* body, PyObject* headers,
                                  size_t max_response_bytes, probe::RequestDecision& decision,
                                  bool bytes_headers, bool no_body_statuses, bool upgrade) {
    if (!PyLong_CheckExact(status) || !PyBytes_CheckExact(body) || !PyTuple_CheckExact(headers))
        return false;
    int overflow = 0;
    const auto code = PyLong_AsLongAndOverflow(status, &overflow);
    if (PyErr_Occurred()) throw py::error_already_set();
    if (overflow || (code < 200 && !(code == 101 && upgrade && no_body_statuses)) || code > 599)
        return false;
    if (!no_body_statuses && (code == 204 || code == 304)) return false;
    if (static_cast<size_t>(PyBytes_GET_SIZE(body)) > max_response_bytes) return false;
    const auto count = PyTuple_GET_SIZE(headers);
    if (count > 128) return false;

    // Check every shape and wire size before copying header strings or the body.
    // Latin-1 contributes one byte per Unicode code point when it is encodable.
    size_t remaining = 8192;
    for (Py_ssize_t i = 0; i < count; ++i) {
        auto* pair = PyTuple_GET_ITEM(headers, i);
        if (!PyTuple_CheckExact(pair) || PyTuple_GET_SIZE(pair) != 2) return false;
        for (Py_ssize_t j = 0; j < 2; ++j) {
            auto* value = PyTuple_GET_ITEM(pair, j);
            size_t length;
            if (bytes_headers) {
                if (!PyBytes_CheckExact(value)) return false;
                length = static_cast<size_t>(PyBytes_GET_SIZE(value));
            } else {
                if (!PyUnicode_CheckExact(value)) return false;
                if (PyUnicode_READY(value) < 0) throw py::error_already_set();
                length = static_cast<size_t>(PyUnicode_GET_LENGTH(value));
            }
            if (length > remaining) return false;
            remaining -= length;
        }
        if (remaining < 4) return false;
        remaining -= 4;
    }

    std::vector<std::pair<std::string, std::string>> owned_headers;
    owned_headers.reserve(static_cast<size_t>(count));
    for (Py_ssize_t i = 0; i < count; ++i) {
        auto* pair = PyTuple_GET_ITEM(headers, i);
        std::string name, value;
        if (bytes_headers) {
            auto* n = PyTuple_GET_ITEM(pair, 0);
            auto* v = PyTuple_GET_ITEM(pair, 1);
            name.assign(PyBytes_AS_STRING(n), static_cast<size_t>(PyBytes_GET_SIZE(n)));
            value.assign(PyBytes_AS_STRING(v), static_cast<size_t>(PyBytes_GET_SIZE(v)));
        } else if (!copy_latin1(PyTuple_GET_ITEM(pair, 0), name) ||
                   !copy_latin1(PyTuple_GET_ITEM(pair, 1), value)) return false;
        owned_headers.emplace_back(std::move(name), std::move(value));
    }
    if (!probe::valid_http_response(static_cast<int>(code), owned_headers, no_body_statuses, upgrade))
        return false;
    decision.body.assign(PyBytes_AS_STRING(body), static_cast<size_t>(PyBytes_GET_SIZE(body)));
    decision.code = static_cast<int>(code);
    decision.headers = std::move(owned_headers);
    return true;
}

bool checked_http_response(py::tuple item, size_t max_response_bytes,
                           probe::RequestDecision& decision, bool bytes_headers,
                           bool no_body_statuses = false, bool upgrade = false) {
    return checked_http_response_fields(item[2].ptr(), item[3].ptr(), item[4].ptr(),
                                         max_response_bytes, decision, bytes_headers, no_body_statuses,
                                         upgrade);
}

// The request inline_call runs the handler for, and whether the handler queued
// pieces of a streamed response for it meanwhile (Engine._queue_stream_item
// says so through inline_streamed): its answer then follows them through the
// queue. Used only with the GIL held, by the thread that polls the shard.
uint64_t inline_request = 0;
bool inline_request_streamed = false;

// Whether this thread holds the GIL. (PyGILState_Check() always says so once
// the process has made a subinterpreter.)
bool holds_gil() { return py::detail::get_thread_state_unchecked() != nullptr; }

// The same-thread mode's shard for this thread to run (Runtime::running). It
// waits without the GIL: the other thread's shard may be in a handler.
std::unique_lock<std::recursive_mutex> take_shard(probe::Runtime& runtime) {
    std::unique_lock turn(runtime.running(), std::try_to_lock);
    if (!turn.owns_lock()) {
        py::gil_scoped_release release;
        turn.lock();
    }
    return turn;
}
bool shard_turn(probe::Runtime& runtime) {
    const auto turn = take_shard(runtime);
    return runtime.turn();
}
void shard_deliver(probe::Runtime& runtime, bool unanswered) {
    const auto turn = take_shard(runtime);
    runtime.deliver(unanswered);
}

// ServerConfig::inline_call: a complete request handed to Python on its shard's
// own thread (the same-thread mode's poll(), which holds the GIL), as
// Engine._serve_now serves a plain function handler: the handler is called
// here, in a copy of the current context as a Task would run it. Python
// answers as a queued request's handler does, without the id and shard:
// (status, body, headers), or with a decision kind and its value (a HEAD
// response's Content-Length, or CACHED and its lifetime), checked as
// resolve_http_responses_checked checks them. Any other outcome (an exception,
// None, an awaitable, another shape, a streamed response) goes on in
// Engine._inline_outcome, which may answer later. Errors answer 500: nothing
// reaches the shard's handler.
int inline_call(const probe::ServerConfig& config, probe::RequestEvent& event,
                probe::RequestDecision& decision) {
    if (!holds_gil()) return -1;  // the poller waits in a stop: the queue takes it
    auto* engine = static_cast<PyObject*>(config.inline_engine);
    auto* registry = static_cast<PyObject*>(config.inline_connections);
    auto* stats = static_cast<PyObject*>(config.inline_stats);
    static PyObject *closed_name = nullptr, *outcome_name = nullptr, *started = nullptr, *finished = nullptr;
    try {
        if (!finished) {  // each name once; `finished` last, when the others are there
            if (!closed_name) closed_name = PyUnicode_InternFromString("_closed");
            if (!outcome_name) outcome_name = PyUnicode_InternFromString("_inline_outcome");
            if (!started) started = PyUnicode_InternFromString("python_application_started");
            if (closed_name && outcome_name && started)
                finished = PyUnicode_InternFromString("python_application_finished");
            if (!finished) throw py::error_already_set();
        }
        // As drain_requests_owned: a connection's first request registers it.
        if (registry && event.sequence == 1 && event.connection) {
            auto key = py::reinterpret_steal<py::object>(PyLong_FromUnsignedLongLong(event.connection));
            if (!key || PyDict_SetItem(registry, key.ptr(), Py_None) < 0) throw py::error_already_set();
        }
        auto closed = py::reinterpret_steal<py::object>(PyObject_GetAttr(engine, closed_name));
        const int closing = closed ? PyObject_IsTrue(closed.ptr()) : -1;
        if (closing < 0) throw py::error_already_set();
        if (closing) {  // as a queued request to a closed Engine
            decision.code = 503;
            return 1;
        }
        const uint64_t id = event.id;
        const unsigned shard = event.shard;
        py::object request = make_request(std::move(event));
        auto context = py::reinterpret_steal<py::object>(PyContext_CopyCurrent());
        if (!context || PyContext_Enter(context.ptr()) < 0) throw py::error_already_set();
        const auto outer = std::exchange(inline_request, id);
        const bool outer_streamed = std::exchange(inline_request_streamed, false);
        auto result = py::reinterpret_steal<py::object>(
            PyObject_CallOneArg(static_cast<PyObject*>(config.inline_handler), request.ptr()));
        const bool streamed = std::exchange(inline_request_streamed, outer_streamed);
        inline_request = outer;
        if (PyContext_Exit(context.ptr()) < 0) throw py::error_already_set();
        const auto shape = result && PyTuple_CheckExact(result.ptr()) ? PyTuple_GET_SIZE(result.ptr()) : 0;
        if ((shape == 3 || shape == 5) && !streamed) {
            // Counted as Engine._plain_answer counts an answer.
            if (count(stats, started) < 0 || count(stats, finished) < 0) throw py::error_already_set();
        } else {
            auto error = py::reinterpret_steal<py::object>(result ? nullptr : PyErr_GetRaisedException());
            py::object id_value = py::int_(id), shard_value = py::int_(shard);
            PyObject* args[] = {engine, id_value.ptr(), shard_value.ptr(), request.ptr(),
                                result ? result.ptr() : Py_None, error ? error.ptr() : Py_None,
                                streamed ? Py_True : Py_False};
            result = py::reinterpret_steal<py::object>(PyObject_VectorcallMethod(
                outcome_name, args, 7 | PY_VECTORCALL_ARGUMENTS_OFFSET, nullptr));
            if (!result) throw py::error_already_set();
            if (result.is_none()) return 0;
        }
        auto* answer = result.ptr();
        const auto size = PyTuple_CheckExact(answer) ? PyTuple_GET_SIZE(answer) : 0;
        bool valid = (size == 3 || size == 5) &&
                     checked_http_response_fields(PyTuple_GET_ITEM(answer, 0), PyTuple_GET_ITEM(answer, 1),
                                                  PyTuple_GET_ITEM(answer, 2), config.max_response_bytes,
                                                  decision, config.inline_bytes_headers,
                                                  config.application_dispatch_all, false);
        if (valid && size == 5) {
            auto* kind = PyTuple_GET_ITEM(answer, 3);
            auto* value = PyTuple_GET_ITEM(answer, 4);
            valid = PyLong_CheckExact(kind) && PyLong_CheckExact(value);
            // The kind's high bits: the response's CORS policy (RequestDecision::cors).
            const int raw = valid ? py::cast<int>(py::handle(kind)) : 0;
            decision.cors = valid && raw >= 0 ? static_cast<unsigned>(raw >> 8) : 0;
            if (valid && (raw & 0xff) == probe::DecisionKind::cached)
                decision.cache_ms = py::cast<uint32_t>(py::handle(value));
            else if (valid && (raw & 0xff) == probe::DecisionKind::complete)
                decision.content_length = py::cast<int64_t>(py::handle(value));
            else
                valid = false;
        }
        if (!valid) decision = probe::RequestDecision{decision.id, decision.shard, 500, {}, true, {}};
        return 1;
    } catch (py::error_already_set& error) {
        error.discard_as_unraisable("the native host's direct call to the application");
    } catch (...) {
    }
    decision = probe::RequestDecision{decision.id, decision.shard, 500, {}, true, {}};
    return 1;
}

// Runs `f` when the scope ends.
template <typename F>
struct Defer {
    F f;
    ~Defer() { f(); }
};
template <typename F>
Defer(F) -> Defer<F>;

// The requests an Engine's shard has handed over for Python's next batch
// (ServerConfig::batch_take). Used only with the GIL held, by the thread that
// polls the shard.
struct Batch {
    std::vector<PyObject*> requests, running;
    uint64_t rounds = 0, ran = 0;  // calls of run(), and the requests they started
    ~Batch() {
        for (auto* request : requests) Py_DECREF(request);
    }
    // The Engine is closing: each request is answered 503, as a queued one.
    // (The stop goes over the same slots, on a thread without the GIL when the
    // program ends meanwhile.)
    void refuse(probe::Runtime& runtime) {
        const auto turn = take_shard(runtime);
        for (auto* request : requests) {
            if (auto* slot = reinterpret_cast<RequestObject*>(request)->slot) slot->state = probe::BatchSlot::refused;
            Py_DECREF(request);
        }
        requests.clear();
    }
    // How long the handlers of one turn of the loop may take before the rest
    // waits for the next, which costs a few microseconds: Config.batch_time.
    using Time = std::chrono::duration<double>;
    bool run(py::handle engine, py::handle handler, py::handle loop, py::handle task_type, py::handle stats,
             size_t limit, Time time);
    // What pump() leaves to Engine._pump (bits).
    enum Left { queued = 1, unanswered = 2 };
    int pump(probe::Runtime& runtime, py::handle engine, py::handle handler, py::handle loop,
             py::handle task_type, py::handle stats, size_t limit, Time time);
};

bool batch_take(const probe::ServerConfig& config, uint64_t id, unsigned shard, const std::string& method,
                probe::ApplicationInput& input, std::string_view body, probe::BatchSlot& slot) {
    if (!holds_gil()) return false;  // the poller waits in a stop: the queue takes it
    auto& requests = static_cast<Batch*>(config.batch)->requests;
    const auto before = requests.size();
    try {
        requests.push_back(nullptr);
        auto* registry = static_cast<PyObject*>(config.inline_connections);
        // As drain_requests_owned: a connection's first request registers it.
        if (registry && input.sequence == 1 && input.connection) {
            auto key = py::reinterpret_steal<py::object>(PyLong_FromUnsignedLongLong(input.connection));
            if (!key || PyDict_SetItem(registry, key.ptr(), Py_None) < 0) throw py::error_already_set();
        }
        Py_ssize_t room = 0;
        auto content = py::reinterpret_steal<py::object>(body.empty() ? nullptr : bodies.make(body, room));
        if (!body.empty() && !content) throw py::error_already_set();
        auto* request = make_request(id, shard, method, std::move(input)).release().ptr();
        auto* object = reinterpret_cast<RequestObject*>(request);
        object->body = content.release().ptr();
        object->room = room;
        object->slot = &slot;
        slot.holder = &object->slot;
        requests.back() = request;
        return true;
    } catch (py::error_already_set& error) {
        error.discard_as_unraisable("the native host's request for Python");
    } catch (...) {
    }
    requests.resize(before);
    return false;
}

// Starts a Task for each request of the batch, as Engine._take_requests does
// for a queued one: handler(request, engine, id, shard) is its coroutine, run
// at once up to its first suspension. The requests past `limit`, and those not
// begun after `time`, wait for the next batch, as do those left when an
// exception that is not an Exception ends the loop as it would there. Returns
// whether every request of the batch is answered: nothing is left to wait for.
bool Batch::run(py::handle engine, py::handle handler, py::handle loop, py::handle task_type, py::handle stats,
                size_t limit, Time time) {
    running.swap(requests);
    ++rounds;
    const auto until = std::chrono::steady_clock::now() + time;
    static PyObject* const keywords = PyTuple_Pack(2, PyUnicode_InternFromString("loop"),
                                                   PyUnicode_InternFromString("eager_start"));
    static PyObject* const done_name = PyUnicode_InternFromString("done");
    static PyObject* const started_name = PyUnicode_InternFromString("python_application_started");
    static PyObject* const finished_name = PyUnicode_InternFromString("python_application_finished");
    size_t next = 0;
    long started = 0, finished = 0;
    bool answered = true;
    auto* const outer = std::exchange(settled_in_batch, &finished);
    auto add = [&](PyObject* name, long number) noexcept {
        if (!number) return;
        PyObject* value = PyDict_GetItemWithError(stats.ptr(), name);
        auto more = py::reinterpret_steal<py::object>(value ? PyLong_FromLong(number) : nullptr);
        auto sum = py::reinterpret_steal<py::object>(more ? PyNumber_Add(value, more.ptr()) : nullptr);
        if (!sum || PyDict_SetItem(stats.ptr(), name, sum.ptr()) < 0) PyErr_WriteUnraisable(stats.ptr());
    };
    // Also when an exception ends it, which is not set in Python meanwhile.
    Defer rest{[&]() noexcept {
        settled_in_batch = outer;
        add(started_name, started);
        add(finished_name, finished);
        // (None were taken meanwhile: the shard is not polled here.)
        running.erase(running.begin(), running.begin() + static_cast<std::ptrdiff_t>(next));
        requests.swap(running);
    }};
    while (next < std::min(running.size(), limit)) {
        if (next && std::chrono::steady_clock::now() >= until) break;
        ++ran;
        auto request = py::reinterpret_steal<py::object>(running[next++]);
        auto* object = reinterpret_cast<RequestObject*>(request.ptr());
        // A stop has refused it: Python never sees it.
        if (!object->slot || object->slot->state != probe::BatchSlot::taken) continue;
        auto id = py::reinterpret_steal<py::object>(PyLong_FromUnsignedLongLong(object->value.id));
        auto shard = py::reinterpret_steal<py::object>(PyLong_FromUnsignedLong(object->value.shard));
        if (!id || !shard) {
            object->slot->state = probe::BatchSlot::refused;
            throw py::error_already_set();
        }
        object->slot->state = probe::BatchSlot::running;
        PyObject* call[] = {nullptr, request.ptr(), engine.ptr(), id.ptr(), shard.ptr()};
        auto coroutine = py::reinterpret_steal<py::object>(
            PyObject_Vectorcall(handler.ptr(), call + 1, 4 | PY_VECTORCALL_ARGUMENTS_OFFSET, nullptr));
        py::object task;
        if (coroutine) {
            PyObject* make[] = {nullptr, coroutine.ptr(), loop.ptr(), Py_True};
            task = py::reinterpret_steal<py::object>(
                PyObject_Vectorcall(task_type.ptr(), make + 1, 1 | PY_VECTORCALL_ARGUMENTS_OFFSET, keywords));
        }
        if (task) {
            ++started;
            // Answered: its coroutine ends without another suspension.
            if (object->slot && object->slot->state == probe::BatchSlot::answered) continue;
            answered = false;
            auto done = py::reinterpret_steal<py::object>(PyObject_CallMethodNoArgs(task.ptr(), done_name));
            if (!done) throw py::error_already_set();
            if (done.ptr() != Py_True) engine.attr("_register_application")(task, id, shard);
            continue;
        }
        py::error_already_set error;
        if (coroutine) {
            try { coroutine.attr("close")(); } catch (py::error_already_set& ignored) { ignored.discard_as_unraisable("close"); }
        }
        if (!error.matches(PyExc_Exception)) throw error;
        answered = false;
        engine.attr("_application_not_started")(id, shard);
    }
    return answered && next == running.size();
}

// Engine._pump's rounds: the shard's turn, Python for the requests it handed
// over, the answers written. Another round costs less than a turn of the loop,
// which has its own once `limit` requests ran or `time` is over (the Engine
// then comes back: more may have come with those just answered) or none came.
// The Engine takes what the queue holds, in a turn of the loop without rounds.
int Batch::pump(probe::Runtime& runtime, py::handle engine, py::handle handler, py::handle loop,
                py::handle task_type, py::handle stats, size_t limit, Time time) {
    int left = 0;
    const auto until = std::chrono::steady_clock::now() + time;
    const auto before = ran;
    for (;;) {
        const bool events = shard_turn(runtime);
        if (events || (!requests.empty() && !runtime.serving())) return ran == before ? queued : unanswered;
        if (requests.empty()) return left;
        if (!run(engine, handler, loop, task_type, stats, limit - (ran - before), until - std::chrono::steady_clock::now()))
            left = unanswered;
        shard_deliver(runtime, false);
        if (ran - before >= limit || std::chrono::steady_clock::now() >= until) return unanswered;
    }
}

// The handling of signals in a process that is forked from one that serves
// (state.signal_here): Python's handlers are not told who sent a signal, and
// wait for C code to return. `python` is Python's own handler, which a signal
// goes to; one from the process's parent at once has the default action if
// that is what it had without the server (`ends`).
struct ForkedSignal {
    struct sigaction python;
    bool ends;
    volatile std::sig_atomic_t by_parent;
} forked_signals[NSIG];
pid_t forked_by = 0;  // gone, if the signal is the one for its death (PR_SET_PDEATHSIG)
void on_forked_signal(int number, siginfo_t* info, void*) {
    auto& signal = forked_signals[number];
    const pid_t sender = info->si_pid;  // 0: the terminal, or outside this pid namespace
    if (sender && (sender == forked_by || sender == ::getppid())) {
        signal.by_parent = 1;
        if (signal.ends) {
            const int error = errno;
            ::signal(number, SIG_DFL);
            ::raise(number);  // taken when this handler returns
            errno = error;
            return;
        }
    }
    signal.python.sa_handler(number);
}
void note_parent(int number, bool ends) {
    forked_by = ::getppid();
    struct sigaction action {};
    ::sigaction(number, nullptr, &action);
    if (action.sa_flags & SA_SIGINFO) return;  // forked again: it is there
    forked_signals[number] = {action, ends, 0};
    action.sa_sigaction = on_forked_signal;
    action.sa_flags |= SA_SIGINFO;
    ::sigaction(number, &action, nullptr);
}
bool sent_by_parent(int number) { return forked_signals[number].by_parent; }

} // namespace

PYBIND11_MODULE(_native, m) {
    m.def("note_parent", &note_parent);
    m.def("sent_by_parent", &sent_by_parent);
    add_request_type(m);
    add_framework_types(m);
    add_credential_guard(m);
    m.def("set_sanic_types", &set_sanic_types);
    m.def("set_header_lookups", &set_header_lookups);
    m.def("set_cookie_lookup", &set_cookie_lookup);
    m.def("set_response_headers", &set_response_headers);
    m.def("set_cors_codes", [](bool on) { cors_codes = on; });
    if (PyModule_AddFunctions(m.ptr(), header_functions) < 0) throw py::error_already_set();
    m.def("set_application_state", &set_application_state);
    m.def("clear_application_state", &clear_application_state);
    // Engine._queue_stream_item: a piece of the response to request_id; when
    // inline_call runs its handler, the answer is to follow the pieces.
    m.def("inline_streamed", [](uint64_t request_id) {
        if (inline_request && request_id == inline_request) inline_request_streamed = true;
    });
    m.attr("ANSWERED_FLUSH") = int(Answered::flush);
    m.attr("QUEUED") = int(Batch::queued);
    m.attr("UNANSWERED") = int(Batch::unanswered);
    py::class_<Batch>(m, "Batch")
        .def(py::init<>())
        .def("__len__", [](const Batch& batch) { return batch.requests.size(); })
        .def_readonly("rounds", &Batch::rounds)
        .def_readonly("ran", &Batch::ran)
        .def("refuse", &Batch::refuse)
        .def("run", [](Batch& batch, py::handle engine, py::handle handler, py::handle loop, py::handle task_type,
                       py::handle stats, size_t limit, double time) {
            return batch.run(engine, handler, loop, task_type, stats, limit, Batch::Time(time));
        })
        .def("pump", [](Batch& batch, probe::Runtime& runtime, py::handle engine, py::handle handler, py::handle loop,
                        py::handle task_type, py::handle stats, size_t limit, double time) {
            return batch.pump(runtime, engine, handler, loop, task_type, stats, limit, Batch::Time(time));
        });
    py::class_<probe::ServerConfig>(m, "ServerConfig")
        .def(py::init<>())
        .def_readwrite("http_port", &probe::ServerConfig::http_port)
        .def_readwrite("max_requests", &probe::ServerConfig::max_requests)
        .def_readwrite("max_bytes", &probe::ServerConfig::max_bytes)
        .def_readwrite("max_body_bytes", &probe::ServerConfig::max_body_bytes)
        .def_readwrite("decision_timeout_ms", &probe::ServerConfig::decision_timeout_ms)
        .def_readwrite("coalesce_notifications", &probe::ServerConfig::coalesce_notifications)
        .def_readwrite("generate_date_header", &probe::ServerConfig::generate_date_header)
        .def_readwrite("max_response_bytes", &probe::ServerConfig::max_response_bytes)
        .def_readwrite("application_dispatch_all", &probe::ServerConfig::application_dispatch_all)
        .def_readwrite("probe_headers", &probe::ServerConfig::probe_headers)
        .def_readwrite("http_host", &probe::ServerConfig::http_host)
        .def_readwrite("listen_fd", &probe::ServerConfig::listen_fd)
        .def_readwrite("unix_path", &probe::ServerConfig::unix_path)
        .def_readwrite("listen_shared", &probe::ServerConfig::listen_shared)
        .def_readwrite("accept_counts", &probe::ServerConfig::accept_counts)
        .def_readwrite("accept_slots", &probe::ServerConfig::accept_slots)
        .def_readwrite("accept_slot", &probe::ServerConfig::accept_slot)
        .def_readwrite("worker_listen_fd", &probe::ServerConfig::worker_listen_fd)
        .def_readwrite("worker_unix_path", &probe::ServerConfig::worker_unix_path)
        .def_readwrite("max_header_bytes", &probe::ServerConfig::max_header_bytes)
        .def_readwrite("keep_alive", &probe::ServerConfig::keep_alive)
        .def_readwrite("keep_alive_timeout_ms", &probe::ServerConfig::keep_alive_timeout_ms)
        .def_readwrite("write_timeout_ms", &probe::ServerConfig::write_timeout_ms)
        .def_readwrite("reason_phrases", &probe::ServerConfig::reason_phrases)
        .def_readwrite("body_window_bytes", &probe::ServerConfig::body_window_bytes)
        .def_readwrite("request_timeout_ms", &probe::ServerConfig::request_timeout_ms)
        .def_readwrite("framework_errors", &probe::ServerConfig::framework_errors)
        .def_readwrite("response_cache", &probe::ServerConfig::response_cache)
        // oldman_server.cors's table from now on, for the server that is made of
        // this configuration too, whether it runs yet or not: the policies, each
        // (any_origin, (origin, ...), ((scheme, suffix), ...), tail lines, vary,
        // preflight lines, reflect_headers), the index of the default one, and
        // whether a route has its own.
        .def_property("cors", nullptr, [](probe::ServerConfig& c,
                                          const std::tuple<py::iterable, unsigned, bool>& fields) {
            probe::CorsTable table;
            for (auto item : std::get<0>(fields)) {
                auto [any_origin, origins, wildcards, tail, vary, preflight, reflect] =
                    item.cast<std::tuple<bool, std::vector<std::string>,
                                         std::vector<std::pair<std::string, std::string>>,
                                         std::string, bool, std::string, bool>>();
                auto policy = std::make_shared<probe::CorsPolicy>();
                policy->any_origin = any_origin;
                policy->origins.insert(origins.begin(), origins.end());
                policy->wildcards = std::move(wildcards);
                policy->tail = std::move(tail);
                policy->vary = vary;
                policy->preflight = std::move(preflight);
                policy->reflect_headers = reflect;
                table.policies.push_back(std::move(policy));
            }
            table.default_index = std::get<1>(fields);
            table.route_policies = std::get<2>(fields);
            c.cors->set(std::move(table));
        })
        // The same-thread mode's direct call (inline_call): the Engine, its plain
        // function handler and stats dict, and the connections dict
        // drain_requests_owned registers connections in. Python keeps them
        // alive while the server runs: the configuration holds them borrowed.
        .def("set_inline", [](probe::ServerConfig& c, py::object engine, py::object handler, py::object stats,
                              py::object connections, bool bytes_headers) {
            if (!PyDict_CheckExact(stats.ptr())) throw py::type_error("stats must be a dict");
            if (!connections.is_none() && !PyDict_CheckExact(connections.ptr()))
                throw py::type_error("connections must be a dict");
            c.inline_call = &inline_call;
            c.inline_engine = engine.ptr();
            c.inline_handler = handler.ptr();
            c.inline_stats = stats.ptr();
            c.inline_connections = connections.is_none() ? nullptr : connections.ptr();
            c.inline_bytes_headers = bytes_headers;
        })
        // The same-thread mode's batches (batch_take), for a handler that has a
        // Task per request.
        .def("set_batch", [](probe::ServerConfig& c, Batch& batch, py::object connections, bool bytes_headers) {
            if (!connections.is_none() && !PyDict_CheckExact(connections.ptr()))
                throw py::type_error("connections must be a dict");
            c.batch_take = &batch_take;
            c.batch = &batch;
            c.inline_bytes_headers = bytes_headers;
            c.inline_connections = connections.is_none() ? nullptr : connections.ptr();
        })
        // (path, status, body bytes, ((name, value), ...)[, cors]) for each path;
        // cors: its CORS policy, as RequestDecision::cors.
        .def_property("fixed_responses",
            [](const probe::ServerConfig& c) {
                py::list out;
                for (const auto& [path, response] : c.fixed_responses)
                    out.append(py::make_tuple(path, response.status, py::bytes(response.body),
                                              py::cast(response.headers)));
                return py::tuple(out);
            },
            [](probe::ServerConfig& c, py::iterable items) {
                std::map<std::string, probe::StoredResponse, std::less<>> fixed;
                for (auto item : items) {
                    auto fields = py::reinterpret_borrow<py::tuple>(item);
                    const unsigned cors = fields.size() > 4 ? fields[4].cast<unsigned>() : 0;
                    auto [path, status, body, headers] =
                        py::tuple(fields[py::slice(0, 4, 1)])
                            .cast<std::tuple<std::string, int, py::bytes, std::vector<std::pair<std::string, std::string>>>>();
                    if (!probe::valid_http_response(status, headers, true))
                        throw py::value_error("invalid fixed response for " + path);
                    fixed.insert_or_assign(std::move(path),
                                           probe::StoredResponse{status, std::string(body), std::move(headers), cors});
                }
                c.fixed_responses = std::move(fixed);
            });
    // The framework's parse_multipart_form for the forms native/multipart.hh accepts:
    // (fields, files) dicts of lists, file parts as file_type(type, body, name);
    // None means the Python parser decides.
    m.def("parse_multipart", [](py::handle body, py::handle boundary, py::handle file_type) -> py::object {
        if (!PyBytes_CheckExact(body.ptr()) || !PyBytes_CheckExact(boundary.ptr())) return py::none();
        const auto parts = probe::multipart::parse(
            std::string_view(PyBytes_AS_STRING(body.ptr()), PyBytes_GET_SIZE(body.ptr())),
            std::string_view(PyBytes_AS_STRING(boundary.ptr()), PyBytes_GET_SIZE(boundary.ptr())));
        if (!parts) return py::none();
        py::dict fields, files;
        for (const auto& part : *parts) {
            py::object value;
            if (part.filename) {
                value = file_type(py::str(part.content_type), py::bytes(part.data.data(), part.data.size()),
                                  py::str(*part.filename));
            } else {
                auto* text = PyUnicode_DecodeUTF8(part.data.data(), static_cast<Py_ssize_t>(part.data.size()),
                                                  nullptr);
                if (!text) {  // the Python parser's decode raises
                    PyErr_Clear();
                    return py::none();
                }
                value = py::reinterpret_steal<py::object>(text);
            }
            auto& target = part.filename ? files : fields;
            py::str name(part.name);
            if (target.contains(name)) target[name].cast<py::list>().append(value);
            else target[name] = py::make_tuple(value).cast<py::list>();
        }
        return py::make_tuple(fields, files);
    });
    py::class_<probe::Runtime>(m, "Runtime")
        .def(py::init([](const std::vector<std::variant<int, std::vector<int>>>& shards, probe::ServerConfig server,
                         std::string reactor_backend, bool same_thread) {
                 std::vector<std::vector<int>> cpus;  // a shard's one CPU, or those it may use
                 for (const auto& shard : shards) {
                     if (auto* one = std::get_if<int>(&shard)) cpus.push_back({*one});
                     else cpus.push_back(std::get<std::vector<int>>(shard));
                 }
                 return std::make_unique<probe::Runtime>(std::move(cpus), std::move(server),
                                                         std::move(reactor_backend), same_thread);
             }),
             py::arg("cpus"), py::arg("server") = probe::ServerConfig{}, py::arg("reactor_backend") = std::string{},
             py::arg("same_thread") = false)
        .def("drain_requests_owned", [](probe::Runtime& r, size_t count, py::object connections) {
            auto events = r.drain_requests(count);
            // Framework connections are tracked here, without Python events: the
            // first request of a connection registers it in `connections` (None
            // until Python keeps state for it) and its close removes it, calling
            // connection_lost() on any state kept.
            PyObject* registry = nullptr;
            if (!connections.is_none()) {
                if (!PyDict_CheckExact(connections.ptr())) throw py::type_error("connections must be a dict");
                registry = connections.ptr();
            }
            size_t visible = 0;
            for (const auto& e : events) visible += e.route != "application_closed";
            auto* list = PyList_New(static_cast<Py_ssize_t>(visible));
            if (!list) throw py::error_already_set();
            auto out = py::reinterpret_steal<py::list>(list);
            size_t slot = 0;
            for (auto& e : events) {
                py::object item;
                if (e.route == "application_closed") {
                    if (registry) {
                        auto key = py::reinterpret_steal<py::object>(PyLong_FromUnsignedLongLong(e.parent));
                        if (!key) throw py::error_already_set();
                        auto* kept = PyDict_GetItemWithError(registry, key.ptr());
                        if (!kept && PyErr_Occurred()) throw py::error_already_set();
                        if (kept) {
                            auto state = py::reinterpret_borrow<py::object>(kept);
                            if (PyDict_DelItem(registry, key.ptr()) < 0) throw py::error_already_set();
                            // None or False: no state was created for it.
                            if (state.ptr() != Py_None && state.ptr() != Py_False) {
                                try {
                                    state.attr("connection_lost")();
                                } catch (py::error_already_set& error) {
                                    // The events are off the native queue: the rest
                                    // of the batch must still reach Python.
                                    error.discard_as_unraisable("connection_lost of a native connection");
                                }
                            }
                        }
                    }
                    continue;
                }
                if (e.route == "application") {
                    if (registry && e.sequence == 1 && e.connection) {
                        auto key = py::reinterpret_steal<py::object>(PyLong_FromUnsignedLongLong(e.connection));
                        if (!key || PyDict_SetItem(registry, key.ptr(), Py_None) < 0)
                            throw py::error_already_set();
                    }
                    // A 4-tuple marks a request whose body is still arriving ("more")
                    // or a protocol error to render ("error").
                    if (e.parameter.empty()) {
                        item = py::make_tuple(e.id, e.shard, make_request(std::move(e)));
                    } else {
                        py::str marker(e.parameter == "more" ? "more" : "error");
                        item = py::make_tuple(e.id, e.shard, make_request(std::move(e)), marker);
                    }
                } else {
                    py::object body = e.copied ? py::object(py::bytes(e.body)) : py::object(py::none());
                    // Latin-1 decodes any byte: it cannot fail.
                    item = py::make_tuple(e.id, e.shard, decode_latin1(e.method), decode_latin1(e.route),
                                          e.body_size, std::move(body), decode_latin1(e.parameter), e.parent);
                }
                // Fresh, unpublished list: each slot receives one owned reference.
                PyList_SET_ITEM(out.ptr(), static_cast<Py_ssize_t>(slot++), item.release().ptr());
            }
            // Event reservations expire here; retaining a Python request retains
            // only its plain request data and cannot retain native admission.
            // Accepted risk: running out of memory (or an exception from a
            // signal handler) while building this list loses the batch's rest.
            return out;
        }, py::arg("count"), py::arg("connections") = py::none())
        .def("resolve_http_responses_checked", [](probe::Runtime& r, py::list items,
                                                  size_t max_response_bytes, bool bytes_headers,
                                                  bool no_body_statuses) {
            std::vector<probe::RequestDecision> owned;
            owned.reserve(items.size());
            size_t invalid = 0;
            for (auto value : items) {
                if (!PyTuple_CheckExact(value.ptr()))
                    throw py::type_error("HTTP response must be a tuple");
                auto item = py::reinterpret_borrow<py::tuple>(value);
                const auto size = item.size();
                if (size < 5 || size > 7)
                    throw py::value_error(
                        "HTTP response must contain id, shard, status, body, headers[, kind[, length]]");
                probe::RequestDecision decision{response_id(item[0]), response_shard(item[1]), 500, {}, true, {}};
                int kind = probe::DecisionKind::complete;
                unsigned cors = 0;
                if (size >= 6) {
                    if (!PyLong_CheckExact(item[5].ptr())) throw py::type_error("decision kind must be int");
                    kind = py::cast<int>(item[5]);
                    // The high bits: the response's CORS policy (RequestDecision::cors).
                    if (kind >= 0) {
                        cors = static_cast<unsigned>(kind >> 8);
                        kind &= 0xff;
                    }
                    if (kind < probe::DecisionKind::complete || kind > probe::DecisionKind::cached)
                        throw py::value_error("unknown decision kind");
                }
                if (kind == probe::DecisionKind::body_read) {
                    // The handler read this many bytes of the request body.
                    if (size != 7 || !PyLong_CheckExact(item[6].ptr()))
                        throw py::value_error("body_read needs the bytes read");
                    decision.kind = kind;
                    decision.code = 0;
                    decision.content_length = py::cast<int64_t>(item[6]);
                } else if (kind == probe::DecisionKind::cached) {
                    // A complete response the shard may keep for item[6] ms.
                    if (size != 7 || !PyLong_CheckExact(item[6].ptr()))
                        throw py::value_error("a cached response needs its lifetime");
                    if (checked_http_response(item, max_response_bytes, decision, bytes_headers,
                                              no_body_statuses, false))
                        decision.cache_ms = py::cast<uint32_t>(item[6]);
                    else
                        ++invalid;
                } else if (kind >= probe::DecisionKind::stream_data) {
                    // A later piece of a streamed response: its data only.
                    auto* data = item[3].ptr();
                    decision.kind = kind;
                    decision.code = 0;
                    if (PyBytes_CheckExact(data) &&
                        static_cast<size_t>(PyBytes_GET_SIZE(data)) <= max_response_bytes) {
                        decision.body.assign(PyBytes_AS_STRING(data), static_cast<size_t>(PyBytes_GET_SIZE(data)));
                    } else {
                        decision.kind = probe::DecisionKind::stream_abort;
                        ++invalid;
                    }
                } else if (checked_http_response(item, max_response_bytes, decision, bytes_headers,
                                                 no_body_statuses,
                                                 kind == probe::DecisionKind::stream_start)) {
                    // A 101 only starts a tunnel.
                    decision.kind = kind;
                    if (size == 7) decision.content_length = py::cast<int64_t>(item[6]);
                } else {
                    ++invalid;
                    if (kind == probe::DecisionKind::stream_start)
                        decision.retire = false;  // complete 500 plus a terminal event for Python
                }
                decision.cors = cors;
                owned.push_back(std::move(decision));
            }
            // Framing errors abort the entire batch; invalid user fields instead
            // produce one empty 500. Only plain owned decisions leave the GIL.
            py::gil_scoped_release release;
            r.resolve_requests(std::move(owned));
            return invalid;
        }, py::arg("items"), py::arg("max_response_bytes"),
           py::kw_only(), py::arg("bytes_headers") = false, py::arg("no_body_statuses") = false)
        .def("server_stats", [](const probe::Runtime& r) {
            auto s = r.server_stats();
            auto d = py::cast(s.totals).cast<py::dict>();
            d["shards"] = py::cast(s.shards);
            return d;
        })
        .def("fd", &probe::Runtime::fd)
        .def("fallback", &probe::Runtime::fallback)
        .def("clear_notification", &probe::Runtime::clear_notification)
        .def("submit_file", [](probe::Runtime& r, uint64_t id, int operation, std::string path,
                               uint64_t offset, int64_t length) {
            // The shard opens it as a C string, which would end at a NUL: refused
            // as Python's own file functions do.
            if (path.find('\0') != std::string::npos) throw py::value_error("embedded null byte");
            py::gil_scoped_release release;
            r.submit_file(id, operation, std::move(path), offset, length);
        })
        // (id, value, errno): value is the bytes read, or the 13 numbers of a
        // file_stat or file_open (os.stat order, the three times in nanoseconds).
        .def("drain_files", [](probe::Runtime& r, size_t count) {
            std::vector<probe::FileResult> items;
            { py::gil_scoped_release release; items = r.drain_files(count); }
            py::list result;
            for (auto& item : items) {
                py::object value;
                if (item.error) {
                    value = py::none();
                } else if (item.operation == probe::FileOperation::file_read) {
                    value = py::bytes(item.data);
                } else {
                    py::tuple numbers(item.stat.size());
                    for (size_t i = 0; i < item.stat.size(); ++i) {
                        const bool time = i >= 7 && i <= 9;
                        numbers[i] = time ? py::int_(static_cast<int64_t>(item.stat[i])) : py::int_(item.stat[i]);
                    }
                    value = std::move(numbers);
                }
                result.append(py::make_tuple(item.id, std::move(value), item.error));
            }
            return result;
        })
        .def("stats", [](const probe::Runtime& r) {
            auto s = r.stats();
            py::dict d;
            d["live_workers"] = s.live_workers;
            d["state"] = s.state;
            d["error"] = s.error;
            return d;
        })
        .def("shards", [](const probe::Runtime& r) {
            py::list out;
            for (const auto& s : r.shards()) {
                py::dict d;
                d["shard"] = s.shard; d["tid"] = s.tid;
                d["affinity"] = s.affinity; d["backend"] = s.backend;
                out.append(d);
            }
            return out;
        })
        // Bound class arguments are copied while the GIL is held: with
        // call_guard the copy would read the Python-owned object without it.
        .def("start_server", [](probe::Runtime& r, const probe::ServerConfig& server) {
            auto owned = server;
            py::gil_scoped_release release;
            return r.start_server(std::move(owned));
        }, py::arg("server"))
        .def("drain_server", &probe::Runtime::drain_server, py::arg("generation") = 0,
             py::call_guard<py::gil_scoped_release>())
        .def("stop_server", &probe::Runtime::stop_server, py::arg("generation") = 0,
             py::call_guard<py::gil_scoped_release>())
        .def("stop", &probe::Runtime::stop, py::call_guard<py::gil_scoped_release>())
        .def("join", &probe::Runtime::join, py::call_guard<py::gil_scoped_release>())
        .def("close_fd", [](probe::Runtime& r) {
            const auto turn = take_shard(r);  // a loop may poll still
            r.close_fd();
        })
        // The shard's work runs on this thread, holding the GIL: it touches no
        // Python object.
        .def("poll", [](probe::Runtime& r) {
            const auto turn = take_shard(r);
            return r.poll();
        })
        .def("poll_here", &probe::Runtime::poll_here)
        .def("turn", &shard_turn)
        // Same-thread mode: the batch's connections go on.
        .def("deliver", &shard_deliver)
        .def("serving", &probe::Runtime::serving)
        .def("reactor_fd", &probe::Runtime::reactor_fd);
}
