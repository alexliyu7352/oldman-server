#pragma once
#include <Python.h>
#include <datetime.h>
#include <algorithm>
#include <array>
#include <cstring>
#include <list>
#include <memory>
#include <stdexcept>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

#include "expression.hh"

// The routes of a finalized router as oldman_server.native.routes describes
// them, matched as Router.get() matches them: BaseRouter.resolve with the
// router's generated find_route. The parameter types of the application's own
// are called from here, as is Python's engine for an expression that
// expression.hh does not take, or that takes it long. An answer is a route,
// the path as text where no route takes it, with any method, or None: then
// Router.get() has an error to raise (another method), or to look itself.
namespace probe::routes {
struct Owned {
    PyObject* object;
    explicit Owned(PyObject* object) : object(object) {}
    Owned(const Owned&) = delete;
    ~Owned() { Py_XDECREF(object); }
};
inline PyObject*& slot(PyObject* object, Py_ssize_t offset) {
    return *reinterpret_cast<PyObject**>(reinterpret_cast<char*>(object) + offset);
}
// Where an object of the type has what it keeps in that slot; -1 when it is no
// slot, or not one of the type's.
inline Py_ssize_t slot_of(PyTypeObject* type, const char* name) {
    const Owned member{PyObject_GetAttrString(reinterpret_cast<PyObject*>(type), name)};
    if (!member.object) PyErr_Clear();
    if (!member.object || !Py_IS_TYPE(member.object, &PyMemberDescr_Type) ||
        !PyType_IsSubtype(type, PyDescr_TYPE(member.object)))
        return -1;
    const auto* at = reinterpret_cast<PyMemberDescrObject*>(member.object)->d_member;
    return at->type == Py_T_OBJECT_EX ? at->offset : -1;
}
// How the text of a parameter becomes its value.
struct Type {
    enum Kind {
        literal,  // (not a parameter: the text of the route)
        text,     // not empty
        any,
        integer,
        real,
        date,
        uuid,
        slug,
        alpha,
        file,  // a name and its extension, taken apart at the end
        call,  // what `cast` returns, unless that raises ValueError
    } kind = text;
    PyObject* cast = nullptr;  // also for what an unusual spelling means
};
struct Param {
    PyObject* name;
    std::size_t segment;
    int dots;           // in the extension of a file name; -1: not one
    Type stem;          // of the file name without it
    PyObject* process;  // sets the parameters from a value that is a tuple
};
// A route of the router, whose handler the application may replace.
struct Route {
    PyObject* object = nullptr;
    Py_ssize_t handler = -1;  // where that is in the object, if it has a slot for it
};
struct Choice {
    Route route;
    std::vector<std::string> methods;
    std::vector<Param> params;
    bool unquote;
    bool exact;      // not for a path with a slash more
    bool cached;     // what was found for a URL is kept, where a type was called
    PyObject* host;  // text, or null
};
// What a declaration asks of a file name: an extension of so many dots, one of
// these if there are any, and a stem of the type; or whatever `asks` says of
// the value.
struct Limit {
    std::size_t segment;
    int dots;
    std::vector<std::string> extensions;
    Type stem;
    PyObject* asks;
};
// An expression for the whole path, and what becomes of its groups.
struct Whole {
    struct Value {
        std::size_t segment;
        Py_ssize_t group;
        Type type;
        bool kept;  // the value is what the segment gave: here for `owns`
    };
    std::unique_ptr<expression::Expression> native;  // null: `pattern` tells
    PyObject* pattern;
    std::vector<Value> values;  // but those the segments gave
    // Expressions of the application's types, each of which has to match all
    // of the value with the number, in the router's order.
    std::vector<std::pair<std::size_t, PyObject*>> owns;
};
// Routes of the same segments.
struct Group {
    std::vector<Limit> limits;
    std::vector<Whole> wholes;  // the first that matches; none: the segments did
    std::vector<Choice> choices;
    bool hosted = false;
    bool cached = false;    // for one of the choices
    bool uncached = false;  // for one of them
};
struct Node {
    Type type;
    std::string part;
    bool cached = false;    // for a route from here on
    bool uncached = false;  // for one of them
    std::vector<Node> children;
    std::vector<std::size_t> typed;  // the children that are not text
    std::unordered_map<std::string_view, std::size_t> texts;  // those that are, by it
    std::vector<Group> groups;       // of the paths that end here
};
struct Hash {
    using is_transparent = void;
    std::size_t operator()(std::string_view value) const { return std::hash<std::string_view>{}(value); }
};

// What was found for the last `size` URLs whose route has a parameter type of
// the application's own: nothing here knows what a call of that takes.
class Cache {
    struct Entry {
        std::string key;
        PyObject* found;
    };
    std::list<Entry> entries;  // the last asked for first
    std::unordered_map<std::string_view, std::list<Entry>::iterator> places;

public:
    std::size_t size = 0;
    PyObject* find(std::string_view key) {
        const auto place = places.find(key);
        if (place == places.end()) return nullptr;
        entries.splice(entries.begin(), entries, place->second);
        return place->second->found;
    }
    void keep(std::string key, PyObject* found) {
        if (places.contains(key)) return;  // found meanwhile by what the types call
        if (entries.size() < size) {
            entries.push_front({std::move(key), Py_NewRef(found)});
            places.emplace(entries.front().key, entries.begin());
            return;
        }
        // The one asked for longest ago, with its memory, becomes this one.
        auto place = places.extract(entries.back().key);
        entries.splice(entries.begin(), entries, std::prev(entries.end()));
        entries.front().key.swap(key);
        auto* old = std::exchange(entries.front().found, Py_NewRef(found));
        place.key() = entries.front().key;
        places.insert(std::move(place));
        Py_DECREF(old);  // may run anything
    }
    int visit(visitproc visit, void* arg) const {
        for (const auto& entry : entries) Py_VISIT(entry.found);
        return 0;
    }
    ~Cache() {
        for (const auto& entry : entries) Py_DECREF(entry.found);
    }
};

struct Static {  // for one method
    std::string method;
    Route route;
    bool exact;
};
struct Table {
    std::vector<PyObject*> held;  // every object the rest points to
    std::unordered_map<std::string, std::vector<Static>, Hash, std::equal_to<>> paths;
    Node root;
    std::size_t depth = 0;     // the most segments of a route in the tree
    std::vector<Group> wholes;  // the routes with a <name:path>
    std::size_t empty_ends = 0;
    bool receive_body = true;  // route() does, for a handler that takes it
    std::vector<std::string> methods;  // that any route has
    PyObject* hosts = nullptr;         // of the routes for one, a set
    PyObject* unquote = nullptr;
    Cache cache;
    ~Table() {
        for (auto* object : held) Py_DECREF(object);
    }
    PyObject* hold(PyObject* object) {
        held.push_back(Py_NewRef(object));
        return object;
    }
    bool has(std::string_view method) const {
        return std::find(methods.begin(), methods.end(), method) != methods.end();
    }
    void add(const std::string& method) {
        if (!has(method)) methods.push_back(method);
    }
};
struct TableObject {
    PyObject_HEAD
    Table* table;
};
// Where a request of the framework's has what its route is found by, and gets
// what is found (bridge.cc's set_sanic_types()).
inline struct Requests {
    PyTypeObject* type = nullptr;
    Py_ssize_t target = 0, method = 0, app = 0, route = 0, match_info = 0, body = 0, stream = 0;
    PyObject* not_found = nullptr;  // the exception
    // request.stream (_BufferedExchange), and its body that has arrived.
    PyTypeObject* exchange = nullptr;
    struct {
        Py_ssize_t body, request_body, more_body, request_max_size;
    } x{};
} requests;

constexpr std::size_t most_segments = expression::most_values;
enum class Found {
    no,       // (yet): the next one may be it
    yes,
    refused,  // there is none for this method and host, but perhaps for the
              // path without its last slash
    error,
    fixed,  // `route`: of a fixed path
    known,  // `answer`: in the cache
};

// The segments of the path, and what they are for the route's parameters.
struct Match {
    // Set as they are added: clearing all of it takes as long as a match.
    union {
        std::string_view segments[most_segments];
    };
    PyObject* values[most_segments];  // null: the text itself
    std::size_t count = 0;
    Match() {}
    Match(const Match&) = delete;
    void add(std::string_view segment) {
        values[count] = nullptr;
        std::construct_at(&segments[count++], segment);
    }
    void copy(const Match& other) {
        clear();
        for (; count < other.count; ++count) {
            values[count] = Py_XNewRef(other.values[count]);
            std::construct_at(&segments[count], other.segments[count]);
        }
    }
    void set(std::size_t at, std::string_view segment) {  // of those there are
        std::construct_at(&segments[at], segment);
        Py_CLEAR(values[at]);
    }
    void clear() {
        while (count) Py_CLEAR(values[--count]);
    }
    ~Match() { clear(); }
};

// ---- the types ----
constexpr bool digit(char c) { return c >= '0' && c <= '9'; }
inline bool small(char c) { return c >= 'a' && c <= 'z'; }
inline bool letter(char c) { return small(c) || (c >= 'A' && c <= 'Z'); }
inline PyObject* string(std::string_view text) {
    return PyUnicode_DecodeASCII(text.data(), static_cast<Py_ssize_t>(text.size()), nullptr);
}
inline bool ascii(std::string_view text) {
    std::uint64_t all = 0;
    for (; text.size() >= 8; text.remove_prefix(8)) {
        std::uint64_t eight;
        std::memcpy(&eight, text.data(), 8);
        all |= eight;
    }
    for (char c : text) all |= static_cast<unsigned char>(c);
    return !(all & 0x8080808080808080u);
}
constexpr int hexadecimal(char c) {
    if (digit(c)) return c - '0';
    c = static_cast<char>(c | 32);
    return c >= 'a' && c <= 'f' ? c - 'a' + 10 : -1;
}
// Where the extension with so many dots begins, after its own; npos without
// one, or a name before it.
inline std::size_t extension(std::string_view text, int dots) {
    auto at = text.size();
    for (; dots >= 0; --dots) {
        if (!at) return text.npos;
        at = text.rfind('.', at - 1);
        if (at == text.npos) return at;
    }
    return at ? at + 1 : text.npos;
}
inline bool file(std::string_view text) {  // as the ext type splits it: no part is empty
    return text.find('.') != text.npos && text.front() != '.' && text.back() != '.' &&
           text.find("..") == text.npos;
}
inline bool slug(std::string_view text) {
    bool dash = true;
    for (char c : text) {
        if (c == '-' && dash) return false;
        dash = c == '-';
        if (!dash && !digit(c) && !small(c)) return false;
    }
    return !dash;
}
// The two below: a value, or null without an exception for a spelling that is
// not the usual one.
inline PyObject* uuid(std::string_view text, PyObject* type) {
    auto* const kind = reinterpret_cast<PyTypeObject*>(type);  // (always uuid.UUID)
    static const Py_ssize_t number_slot = slot_of(kind, "int"), safe_slot = slot_of(kind, "is_safe");
    static PyObject* const unknown = [] {
        auto* module = PyImport_ImportModule("uuid");
        auto* safe = module ? PyObject_GetAttrString(module, "SafeUUID") : nullptr;
        auto* value = safe ? PyObject_GetAttrString(safe, "unknown") : nullptr;
        Py_XDECREF(module);
        Py_XDECREF(safe);
        return value;
    }();
    if (text.size() != 36 || !unknown || number_slot < 0 || safe_slot < 0) return nullptr;
    if (text[8] != '-' || text[13] != '-' || text[18] != '-' || text[23] != '-') return nullptr;
    static constexpr auto digits = [] {
        std::array<signed char, 256> out{};
        for (std::size_t c = 0; c < out.size(); ++c)
            out[c] = static_cast<signed char>(hexadecimal(static_cast<char>(c)));
        return out;
    }();
    static constexpr unsigned char pairs[] = {0, 2, 4, 6, 9, 11, 14, 16, 19, 21, 24, 26, 28, 30, 32, 34};
    unsigned char bytes[16];
    int any = 0;  // negative with one that is no digit
    for (std::size_t i = 0; i < 16; ++i) {
        const int high = digits[static_cast<unsigned char>(text[pairs[i]])];
        const int low = digits[static_cast<unsigned char>(text[pairs[i] + 1u])];
        any |= high | low;
        bytes[i] = static_cast<unsigned char>(high << 4 | low);
    }
    if (any < 0) return nullptr;
#if PY_VERSION_HEX >= 0x030D0000
    auto* number = PyLong_FromUnsignedNativeBytes(bytes, 16, Py_ASNATIVEBYTES_BIG_ENDIAN);
#else
    auto* number = _PyLong_FromByteArray(bytes, 16, 0, 0);
#endif
    // Into its slots, as the class's own _from_int does: __setattr__ refuses.
    auto* value = number ? kind->tp_alloc(kind, 0) : nullptr;
    if (!value) {
        Py_XDECREF(number);
        return nullptr;
    }
    slot(value, number_slot) = number;
    slot(value, safe_slot) = Py_NewRef(unknown);
    return value;
}
inline PyObject* real(std::string_view text) {
    char buffer[40];
    if (text.size() >= sizeof buffer) return nullptr;
    bool digits = false, point = false;
    for (std::size_t i = 0; i < text.size(); ++i) {
        if (digit(text[i])) digits = true;
        else if (text[i] == '.' && !point) point = true;
        else if (text[i] != '-' || i) return nullptr;
    }
    if (!digits) return nullptr;
    *std::copy(text.begin(), text.end(), buffer) = '\0';
    const double value = PyOS_string_to_double(buffer, nullptr, nullptr);
    return value == -1.0 && PyErr_Occurred() ? nullptr : PyFloat_FromDouble(value);
}
// What the type's function makes of `argument`, which this takes.
inline Found called(const Type& type, PyObject* argument, PyObject*& value) {
    value = argument ? PyObject_CallOneArg(type.cast, argument) : nullptr;
    Py_XDECREF(argument);
    if (value) return Found::yes;
    if (!PyErr_ExceptionMatches(PyExc_ValueError)) return Found::error;
    PyErr_Clear();
    return Found::no;
}
// The value of `text`: yes, with `value` null when it is the text itself; no
// when the type refuses it.
inline Found convert(const Type& type, std::string_view text, PyObject*& value) {
    const auto made = [&value](PyObject* object) {
        value = object;
        return object ? Found::yes : Found::error;
    };
    switch (type.kind) {
    case Type::literal:
    case Type::any: return Found::yes;
    case Type::text: return text.empty() ? Found::no : Found::yes;
    case Type::slug: return slug(text) ? Found::yes : Found::no;
    case Type::alpha:
        return !text.empty() && std::all_of(text.begin(), text.end(), letter) ? Found::yes : Found::no;
    case Type::file: return file(text) ? Found::yes : Found::no;
    case Type::integer: {
        const bool minus = !text.empty() && text.front() == '-';
        const auto number = text.substr(minus);
        if (number.empty()) return Found::no;
        if (number.size() <= 18 && std::all_of(number.begin(), number.end(), digit)) {
            long long result = 0;
            for (char c : number) result = result * 10 + (c - '0');
            return made(PyLong_FromLongLong(minus ? -result : result));
        }
        if (std::any_of(number.begin(), number.end(), letter)) return Found::no;
        break;  // "1_000", more digits, ...
    }
    case Type::real: {
        if (text.empty()) return Found::no;
        if (auto* result = real(text)) return made(result);
        if (PyErr_Occurred()) return Found::error;
        // (inf and nan are numbers too.)
        if (letter(text.front()) && !std::strchr("iInN", text.front())) return Found::no;
        break;
    }
    case Type::date: {
        if (text.size() < 8 || text.size() > 10) return Found::no;
        const auto number = [text](std::size_t from, std::size_t size) {
            int result = 0;
            for (char c : text.substr(from, size)) {
                if (!digit(c)) return -1;
                result = result * 10 + (c - '0');
            }
            return result;
        };
        if (text.size() < 10 || text[4] != '-' || text[7] != '-') break;  // "2026-1-2"
        const int year = number(0, 4), month = number(5, 2), day = number(8, 2);
        if (year < 0 || month < 0 || day < 0) break;
        static constexpr int days[] = {31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
        if (!year || !month || month > 12 || !day) return Found::no;
        const bool leap = year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
        if (day > days[month - 1] + (month == 2 && leap)) return Found::no;
        return made(PyDate_FromDate(year, month, day));
    }
    case Type::uuid:
        if (text.size() < 32) return Found::no;
        if (auto* result = uuid(text, type.cast)) return made(result);
        if (PyErr_Occurred()) return Found::error;
        break;  // "{...}", "urn:uuid:...", without its hyphens
    case Type::call: break;
    }
    return called(type, string(text), value);
}

// ---- a request ----
class Search {
    Table& table;
    const std::string_view named;  // the method of the request
    std::string_view method;       // that a route has to have
    PyObject* host;                // text, or null when the routes do not ask for one
    const std::string_view asked;
    PyObject* text = nullptr;  // the path that is tried
    Match match, bound;  // `bound`: with what an expression took
    const Match* taken = nullptr;
    const Choice* choice = nullptr;
    bool looked = false;     // in the cache
    bool keeps = true;       // what is found
    bool elsewhere = false;  // a route takes the path, with another method, host or end
    std::string key;

public:
    const Route* route = nullptr;
    PyObject* answer = nullptr;  // (route, params)
    std::string_view tried;      // of the path, last

    Search(Table& table, std::string_view method, PyObject* host, std::string_view path)
        : table(table), named(method), host(host), asked(path) {}
    ~Search() {
        Py_XDECREF(text);
        Py_XDECREF(answer);
    }

    // Before a type of the application's is called: whether this URL is known.
    // (Longer ones are not kept: how much memory they take would be up to the
    // clients.)
    bool before(bool cached) {
        if (looked || !cached || !table.cache.size || asked.size() > 1024) return answer;
        looked = true;
        std::string_view name;  // of the routes' hosts: any other is none of them
        if (host && PySet_Contains(table.hosts, host) == 1) {
            Py_ssize_t size;
            if (const char* data = PyUnicode_AsUTF8AndSize(host, &size)) name = {data, static_cast<std::size_t>(size)};
        }
        if (PyErr_Occurred()) {
            PyErr_Clear();
            return false;
        }
        key.reserve(named.size() + asked.size() + name.size() + 2);
        key.append(named).append(1, ' ').append(asked).append(1, '\n').append(name);
        answer = Py_XNewRef(table.cache.find(key));
        return answer;
    }
    // Whether what run() found is for the cache, and then into it.
    bool for_cache() const { return looked && keeps && !key.empty() && choice->cached; }
    void keep(PyObject* found) { table.cache.keep(std::move(key), found); }

    // yes: `choice`; fixed: `route`; known: `answer`; no: no route takes the path, whatever
    // the method and the host; refused: one does.
    Found run(std::string_view by) {
        method = by;
        Py_CLEAR(text);
        for (auto path = asked;;) {
            tried = path;
            const bool shorter = path.size() != asked.size();
            if (const auto fixed = table.paths.find(path); fixed != table.paths.end()) {
                for (const auto& one : fixed->second) {
                    if (one.method == method && !(shorter && one.exact)) {
                        route = &one.route;
                        return Found::fixed;
                    }
                }
                return Found::refused;
            }
            auto found = in_tree(path);
            for (const auto& group : table.wholes) {
                if (found != Found::no) break;
                bound.clear();
                found = ends(group, path, true);
            }
            if (found != Found::yes && found != Found::no && found != Found::refused) return found;
            if (found == Found::yes) {
                route = &choice->route;
                return has(*choice) && !(shorter && choice->exact) ? found : Found::refused;
            }
            elsewhere |= found == Found::refused;
            // Once more without the slash at the end, with one less each time
            // but not with a number that no route's end takes.
            const auto bare = path.find_last_not_of('/') + 1;
            const auto slashes = path.size() - bare;
            if (!slashes) return elsewhere ? Found::refused : Found::no;
            path = path.substr(0, bare + std::min(slashes - 1, table.empty_ends));
            Py_CLEAR(text);
        }
    }

private:
    // A function of the application's has refused this path to a route that
    // asks it each time: what is found after that is not kept either.
    Found asks(const Type& type, Found found, bool uncached) {
        if (found == Found::no && type.kind == Type::call && uncached) keeps = false;
        return found;
    }
    bool has(const Choice& one) const {
        return std::find(one.methods.begin(), one.methods.end(), method) != one.methods.end();
    }
    Found in_tree(std::string_view path) {
        match.clear();
        // (An empty path, from one of slashes only, has a segment as "/" has.)
        const auto rest = path.empty() ? path : path.substr(1);
        for (std::size_t start = 0; start <= rest.size();) {
            if (match.count == table.depth) return Found::no;
            const auto stop = std::min(rest.find('/', start), rest.size());
            match.add(rest.substr(start, stop - start));
            start = stop + 1;
        }
        return below(table.root, 0, path);
    }
    Found below(const Node& node, std::size_t depth, std::string_view path) {
        const auto segment = match.segments[depth];
        const bool last = depth + 1 == match.count;
        // Of the fixed texts one can be it; the types are tried in turn, those
        // sorted before it first.
        auto same = node.children.size();
        if (node.texts.empty()) {
            for (std::size_t i = 0; i < node.children.size(); ++i)
                if (node.children[i].type.kind == Type::literal && node.children[i].part == segment) same = i;
        } else if (const auto text = node.texts.find(segment); text != node.texts.end()) {
            same = text->second;
        }
        for (auto typed = node.typed.begin();;) {
            std::size_t index;
            if (typed != node.typed.end() && *typed < same) index = *typed++;
            else if (same != node.children.size()) index = std::exchange(same, node.children.size());
            else return Found::no;
            const auto& child = node.children[index];
            if (last ? child.groups.empty() : child.children.empty()) continue;
            Py_CLEAR(match.values[depth]);
            if (child.type.kind == Type::call && before(child.cached)) return Found::known;
            auto found = asks(child.type, convert(child.type, segment, match.values[depth]), child.uncached);
            if (found == Found::no) continue;
            if (found == Found::yes && last) {
                found = Found::no;
                for (const auto& group : child.groups)
                    if (found = ends(group, path, false); found != Found::no) break;
            } else if (found == Found::yes) {
                found = below(child, depth + 1, path);
            }
            if (found != Found::no) return found;
        }
    }
    // Of the limits, those of `segment` if one is given.
    Found meets(const Group& group, const Match& of, std::size_t segment = std::string_view::npos) {
        for (const auto& limit : group.limits) {
            if (segment != std::string_view::npos && limit.segment != segment) continue;
            if (limit.asks) {
                auto* value = of.values[limit.segment] ? Py_NewRef(of.values[limit.segment])
                                                       : string(of.segments[limit.segment]);
                auto* said = value ? PyObject_CallOneArg(limit.asks, value) : nullptr;
                const int yes = said ? PyObject_IsTrue(said) : -1;
                Py_XDECREF(value);
                Py_XDECREF(said);
                if (yes < 0) return Found::error;
                if (!yes) return asks({Type::call}, Found::no, group.uncached);
                continue;
            }
            const auto text = of.segments[limit.segment];
            const auto at = extension(text, limit.dots);
            if (at == text.npos) return Found::no;
            if (!limit.extensions.empty() &&
                std::find(limit.extensions.begin(), limit.extensions.end(), text.substr(at)) == limit.extensions.end())
                return Found::no;
            if (limit.stem.kind == Type::any) continue;
            if (limit.stem.kind == Type::call && before(group.cached)) return Found::known;
            PyObject* value = nullptr;
            const auto found = asks(limit.stem, convert(limit.stem, text.substr(0, at - 1), value), group.uncached);
            Py_XDECREF(value);
            if (found != Found::yes) return found;
        }
        return Found::yes;
    }
    // The path has the segments of `group`'s routes, or (`spans`) its
    // expression has to match it all.
    Found ends(const Group& group, std::string_view path, bool spans) {
        choice = nullptr;
        taken = &match;
        if (!spans) {
            if (const auto found = meets(group, match); found != Found::yes) return found;
            // As the generated source, which here looks for the host before
            // the expression.
            if (group.hosted)
                if (const auto found = choose(group); found != Found::yes) return found;
        }
        if (!group.wholes.empty()) {
            auto found = Found::no;
            for (const auto& whole : group.wholes) {
                found = matches(whole, group, path, spans);
                if (found != Found::no) break;
            }
            if (found != Found::yes) return found;
        }
        return choice ? Found::yes : choose(group);
    }
    Found choose(const Group& group) {
        for (const auto& one : group.choices) {
            if (group.hosted && !(one.host && host && PyUnicode_Compare(one.host, host) == 0)) continue;
            if (!has(one)) continue;
            choice = &one;
            return Found::yes;
        }
        if (group.hosted || group.choices.size() != 1) {
            // The next path to try may have a route, which would not be asked
            // if a type of these had refused this one.
            if (group.uncached) keeps = false;
            return Found::refused;
        }
        choice = &group.choices.front();  // run() looks at its method
        return Found::yes;
    }
    // Whether the expression takes the path, with its groups in `bound`.
    Found matches(const Whole& whole, const Group& group, std::string_view path, bool spans) {
        std::uint32_t slots[2 * expression::most_values];
        auto answer = whole.native ? expression::match(*whole.native, path, slots) : expression::Answer::unknown;
        if (answer == expression::Answer::no) return Found::no;
        PyObject* result = nullptr;
        if (answer == expression::Answer::unknown) {
            if (!text && !(text = string(path))) return Found::error;
            static PyObject* const match_name = PyUnicode_InternFromString("match");
            PyObject* const arguments[] = {whole.pattern, text};
            result = PyObject_VectorcallMethod(match_name, arguments, 2, nullptr);
            if (!result) return Found::error;
            if (result == Py_None) {
                Py_DECREF(result);
                return Found::no;
            }
        }
        const auto found = take(whole, group, path, spans, slots, result);
        Py_XDECREF(result);
        return found;
    }
    // The text of a group; without data when it is not there.
    static bool group_of(PyObject* result, const std::uint32_t* slots, std::size_t index, Py_ssize_t number,
                         std::string_view path, std::string_view& out) {
        Py_ssize_t from = 0, to = 0;
        if (result) {
            static PyObject* const span_name = PyUnicode_InternFromString("span");
            auto* argument = PyLong_FromSsize_t(number);
            PyObject* const arguments[] = {result, argument};
            auto* span = argument ? PyObject_VectorcallMethod(span_name, arguments, 2, nullptr) : nullptr;
            Py_XDECREF(argument);
            const bool read = span && PyArg_ParseTuple(span, "nn", &from, &to);
            Py_XDECREF(span);
            if (!read) return false;
        } else {
            from = slots[2 * index];
            to = slots[2 * index + 1];
        }
        out = from < 0 ? std::string_view{} : path.substr(static_cast<std::size_t>(from), static_cast<std::size_t>(to - from));
        return true;
    }
    Found take(const Whole& whole, const Group& group, std::string_view path, bool spans, const std::uint32_t* slots,
               PyObject* result) {
        if (whole.values.empty()) return Found::yes;
        std::string_view text;
        for (const auto& [i, own] : whole.owns) {
            if (!group_of(result, slots, i, whole.values[i].group, path, text)) return Found::error;
            static PyObject* const fullmatch_name = PyUnicode_InternFromString("fullmatch");
            auto* argument = object(text);
            PyObject* const arguments[] = {own, argument};
            auto* said = argument ? PyObject_VectorcallMethod(fullmatch_name, arguments, 2, nullptr) : nullptr;
            Py_XDECREF(argument);
            if (!said) return Found::error;
            const bool refused = said == Py_None;
            Py_DECREF(said);
            if (refused) return Found::no;
        }
        // What the tree made of the segments, or none yet.
        taken = &bound;
        if (!spans) bound.copy(match);
        for (std::size_t i = 0; i < whole.values.size(); ++i) {
            const auto& value = whole.values[i];
            if (value.kept) continue;
            if (!group_of(result, slots, i, value.group, path, text)) return Found::error;
            while (bound.count <= value.segment) bound.add({});
            bound.set(value.segment, text);
            auto& made = bound.values[value.segment];
            if (!text.data() && value.type.kind == Type::any) {
                made = Py_NewRef(Py_None);
                continue;
            }
            if (value.type.kind == Type::call && before(group.cached)) return Found::known;
            auto found = asks(
                value.type, text.data() ? convert(value.type, text, made) : called(value.type, object(text), made),
                group.uncached);
            // Before the next is made, which may be an error for this path.
            if (found == Found::yes && spans) found = meets(group, bound, value.segment);
            if (found != Found::yes) return found;
        }
        return Found::yes;
    }
    // None for a group that is not there.
    static PyObject* object(std::string_view text) { return text.data() ? string(text) : Py_NewRef(Py_None); }

public:
    // The parameters of `choice`, into the empty `params`.
    bool parameters(PyObject* params) const {
        static PyObject* const extension_name = PyUnicode_InternFromString("ext");
        const auto store = [params](PyObject* name, PyObject* value) {
            const int stored = value ? PyDict_SetItem(params, name, value) : -1;
            Py_XDECREF(value);
            return stored == 0;
        };
        for (const auto& param : choice->params) {
            const auto text = taken->segments[param.segment];
            auto* value = taken->values[param.segment];
            bool stored;
            if (value && PyTuple_Check(value)) {
                PyObject* const arguments[] = {params, value};
                auto* done = PyObject_Vectorcall(param.process, arguments, 2, nullptr);
                stored = done;
                Py_XDECREF(done);
            } else if (param.dots >= 0 && !value) {
                const auto at = extension(text, param.dots);  // (there is one: meets())
                PyObject* stem = nullptr;
                const auto found = convert(param.stem, text.substr(0, at - 1), stem);
                if (found == Found::no) PyErr_SetString(PyExc_ValueError, "a file name that was one before");
                stored = found == Found::yes && store(param.name, stem ? stem : string(text.substr(0, at - 1))) &&
                         store(extension_name, string(text.substr(at)));
            } else {
                stored = store(param.name, value ? Py_NewRef(value) : string(text));
            }
            if (!stored) return false;
        }
        return !choice->unquote || decode(params);
    }

private:
    // urllib.parse.unquote() for the values that are text.
    bool decode(PyObject* params) const {
        PyObject *name, *value;
        for (Py_ssize_t at = 0; PyDict_Next(params, &at, &name, &value);) {
            if (!PyUnicode_Check(value)) continue;
            const Owned key{Py_NewRef(name)};  // unquote() may ask a text of the application's own type
            PyObject* decoded;
            if (PyUnicode_IS_COMPACT_ASCII(value)) {
                const std::string_view text(reinterpret_cast<const char*>(PyUnicode_1BYTE_DATA(value)),
                                            static_cast<std::size_t>(PyUnicode_GET_LENGTH(value)));
                if (text.find('%') == text.npos) continue;
                std::string bytes;
                bytes.reserve(text.size());
                for (std::size_t i = 0; i < text.size(); ++i) {
                    const int high = text[i] == '%' && i + 2 < text.size() ? hexadecimal(text[i + 1]) : -1;
                    const int low = high < 0 ? -1 : hexadecimal(text[i + 2]);
                    if (low < 0) {
                        bytes.push_back(text[i]);
                    } else {
                        bytes.push_back(static_cast<char>(high << 4 | low));
                        i += 2;
                    }
                }
                decoded = PyUnicode_DecodeUTF8(bytes.data(), static_cast<Py_ssize_t>(bytes.size()), "replace");
            } else {
                decoded = PyObject_CallOneArg(table.unquote, value);
            }
            // (Another value under a name that is there leaves the order.)
            const int stored = decoded ? PyDict_SetItem(params, key.object, decoded) : -1;
            Py_XDECREF(decoded);
            if (stored < 0) return false;
        }
        return true;
    }
};

// What an exception on the way becomes: Router.get() calls the same function
// again, and raises it from where it belongs; not what ends the process.
inline PyObject* left_to_python() {
    if (!PyErr_ExceptionMatches(PyExc_Exception)) return nullptr;
    PyErr_Clear();
    Py_RETURN_NONE;
}
// (A line feed is not in a <name:path>, and could be after its end.)
inline bool for_table(std::string_view path) {
    return !path.empty() && path.front() == '/' && ascii(path) && !std::memchr(path.data(), '\n', path.size());
}
inline PyObject* handler_of(const Route& route) {
    if (route.handler >= 0)
        if (auto* handler = slot(route.object, route.handler)) return Py_NewRef(handler);
    static PyObject* const name = PyUnicode_InternFromString("handler");
    return PyObject_GetAttr(route.object, name);
}
// `automatic`: a route with GET will do, unless that is a WebSocket's (Router._automatic).
inline Found look(Search& search, const Table& table, std::string_view method, bool automatic, PyObject** handler) {
    bool again = automatic && !table.has(method);  // with GET, for a HEAD request
    Found found;
    for (;; again = true) {
        found = search.run(again ? "GET" : method);
        if (found != Found::refused || !automatic || again) break;
    }
    if (found == Found::yes || found == Found::fixed)
        *handler = handler_of(*search.route);
    else if (found == Found::known)
        *handler = handler_of({PyTuple_GET_ITEM(search.answer, 0)});
    else
        return found == Found::no && table.methods.empty() ? Found::refused : found;  // the routes are not here
    if (!*handler) return Found::error;
    if (!again || !PyObject_HasAttrString(*handler, "is_websocket")) return found;
    Py_CLEAR(*handler);
    return Found::refused;
}
// The route (borrowed) that look() found; its parameters into *params, a dict
// that is empty and nobody else's, or a new one when that is null.
inline PyObject* settle(Search& search, Found found, PyObject** params) {
    if (!*params && !(*params = PyDict_New())) return nullptr;
    if (found == Found::known)  // what is kept is every request's
        return PyDict_Update(*params, PyTuple_GET_ITEM(search.answer, 1)) < 0 ? nullptr
                                                                               : PyTuple_GET_ITEM(search.answer, 0);
    auto* route = search.route->object;
    if (found == Found::fixed) return route;
    if (!search.parameters(*params)) {
        auto* error = PyErr_GetRaisedException();
        PyDict_Clear(*params);
        PyErr_SetRaisedException(error);
        return nullptr;
    }
    if (search.for_cache()) {
        const Owned kept{Py_BuildValue("(ON)", route, PyDict_Copy(*params))};
        if (!kept.object) return nullptr;
        search.keep(kept.object);
    }
    return route;
}
inline PyObject* find(Table& table, PyObject* target, PyObject* name, PyObject* host, bool automatic) {
    Py_ssize_t size;
    const char* data = PyUnicode_AsUTF8AndSize(name, &size);
    if (!data) {  // bytes that are not UTF-8: no method, in what a preflight asks for
        PyErr_Clear();
        Py_RETURN_NONE;
    }
    const std::string_view method(data, static_cast<std::size_t>(size));
    if (!PyBytes_CheckExact(target)) Py_RETURN_NONE;
    std::string_view path(PyBytes_AS_STRING(target), static_cast<std::size_t>(PyBytes_GET_SIZE(target)));
    path = path.substr(0, path.find('?'));
    if (!for_table(path)) Py_RETURN_NONE;
    Search search(table, method, host == Py_None || !PyUnicode_GET_LENGTH(host) ? nullptr : host, path);
    PyObject* handler = nullptr;
    const auto found = look(search, table, method, automatic, &handler);
    if (found == Found::error) return left_to_python();
    if (found == Found::refused) Py_RETURN_NONE;
    if (found == Found::no) return string(search.tried);
    Owned params{nullptr};
    auto* route = settle(search, found, &params.object);
    if (!route) {
        Py_DECREF(handler);
        return left_to_python();
    }
    return Py_BuildValue("(ONN)", route, handler, Py_NewRef(params.object));
}
// table.get(path, method, host[, automatic]): (route, route.handler, params);
// text when there is no route for the path, which it is, as Router.get() has
// it in its NotFound; or None.
// The path may have its query after it. `host`: None unless the router's
// routes ask for one. `automatic`: a route with GET will do, unless that is a
// WebSocket's (Router._automatic). (What the host asks is route(); this is for
// CORS preflights, which ask for a method that is not the request's, and for
// the tests, which compare it with Router.get() for any path.)
inline PyObject* get(PyObject* self, PyObject* const* args, Py_ssize_t count) {
    auto* table = reinterpret_cast<TableObject*>(self)->table;
    if (count < 3 || count > 4 || !PyUnicode_Check(args[1]) || (args[2] != Py_None && !PyUnicode_Check(args[2]))) {
        PyErr_SetString(PyExc_TypeError, "get(path, method, host[, automatic])");
        return nullptr;
    }
    const int automatic = count == 4 ? PyObject_IsTrue(args[3]) : 0;
    if (automatic < 0) return nullptr;
    if (!table) Py_RETURN_NONE;
    return find(*table, args[0], args[1], args[2], automatic != 0);
}
// Whether a request's body is received before the handler runs: neither the
// handler nor its route streams it (streams_body in router.py: a view's route
// has the methods that do), and the route does not ignore the body. (No, for
// Python to see, when one of them does not tell.)
inline bool takes_body(PyObject* route, PyObject* handler, PyObject* method) {
    static PyObject* const names[] = {PyUnicode_InternFromString("extra"), PyUnicode_InternFromString("ignore_body"),
                                      PyUnicode_InternFromString("is_stream"), PyUnicode_InternFromString("stream")};
    const Owned extra{PyObject_GetAttr(route, names[0])};
    const Owned ignored{extra.object ? PyObject_GetAttr(extra.object, names[1]) : nullptr};
    const Owned stream{ignored.object == Py_False ? PyObject_GetAttr(extra.object, names[3]) : nullptr};
    if (!ignored.object || !stream.object) PyErr_Clear();
    if (stream.object != Py_False) {
        if (!stream.object || !PyFrozenSet_CheckExact(stream.object)) return false;
        const int listed = PySet_Contains(stream.object, method);
        if (listed < 0) PyErr_Clear();
        if (listed) return false;
    }
#if PY_VERSION_HEX >= 0x030D0000
    const int streams = PyObject_HasAttrWithError(handler, names[2]);
    if (streams < 0) PyErr_Clear();
    return streams == 0;
#else
    return !PyObject_HasAttr(handler, names[2]);
#endif
}
// Request.receive_body() for a body that has all arrived: from the exchange to
// request.body. Left as it is when it is larger than it may be (Python raises).
inline void receive_body(PyObject* request, PyObject* route, PyObject* handler) {
    const Owned stream{Py_XNewRef(slot(request, requests.stream))};
    auto* exchange = stream.object;
    if (!exchange || Py_TYPE(exchange) != requests.exchange || slot(exchange, requests.x.request_body) != Py_True ||
        !takes_body(route, handler, slot(request, requests.method)) || slot(exchange, requests.x.more_body) != Py_False)
        return;
    auto*& body = slot(request, requests.body);
    auto*& arrived = slot(exchange, requests.x.body);
    auto* most = slot(exchange, requests.x.request_max_size);
    if (!body || !PyBytes_CheckExact(body) || PyBytes_GET_SIZE(body) || !arrived || !PyBytes_CheckExact(arrived) ||
        !most || !PyLong_CheckExact(most))
        return;
    int over = 0;
    const long long limit = PyLong_AsLongLongAndOverflow(most, &over);
    if (over < 0 || (!over && PyBytes_GET_SIZE(arrived) > limit)) return;
    std::swap(body, arrived);  // which leaves the exchange the empty one
    Py_SETREF(slot(exchange, requests.x.request_body), Py_NewRef(Py_False));
}
// table.route(request): the handler of its route, with request.route and its
// match info set, for a request of the framework's; NotFound raised when no
// route takes its path; or None: Router.get() is to be asked, for its error.
// A body that has arrived is received as well, for a handler that takes it.
// All of it in one call: each step in Python costs the common request more
// than finding the route does.
inline PyObject* route(PyObject* self, PyObject* request) {
    auto* table = reinterpret_cast<TableObject*>(self)->table;
    if (!requests.type || !PyObject_TypeCheck(request, requests.type)) {
        PyErr_SetString(PyExc_TypeError, "route(request)");
        return nullptr;
    }
    // Held: what the application's types do may put others there.
    Owned target{Py_XNewRef(slot(request, requests.target))}, name{Py_XNewRef(slot(request, requests.method))};
    Owned path_of{nullptr}, host{nullptr};
    if (!table || !target.object || !name.object || !PyUnicode_Check(name.object)) Py_RETURN_NONE;
    std::string_view path;
    if (PyBytes_CheckExact(target.object)) {  // (then it is a plain one: Request._target)
        path = {PyBytes_AS_STRING(target.object), static_cast<std::size_t>(PyBytes_GET_SIZE(target.object))};
        path = path.substr(0, path.find('?'));
        if (path.empty()) Py_RETURN_NONE;
    } else {
        path_of.object = PyObject_GetAttrString(target.object, "path");
        if (!path_of.object) return nullptr;
        if (!PyBytes_CheckExact(path_of.object)) Py_RETURN_NONE;
        path = {PyBytes_AS_STRING(path_of.object), static_cast<std::size_t>(PyBytes_GET_SIZE(path_of.object))};
        if (!for_table(path)) Py_RETURN_NONE;
    }
    Py_ssize_t size;
    const char* data = PyUnicode_AsUTF8AndSize(name.object, &size);
    if (!data) {
        PyErr_Clear();
        Py_RETURN_NONE;
    }
    const std::string_view method(data, static_cast<std::size_t>(size));
    if (PySet_GET_SIZE(table->hosts)) {
        host.object = PyObject_CallMethod(request, "_get_routing_host", nullptr);
        if (!host.object) return nullptr;
        if (!PyUnicode_Check(host.object) || !PyUnicode_GET_LENGTH(host.object)) Py_CLEAR(host.object);
    }
    int automatic = 0;
    if (method == "HEAD") {
        Owned app{Py_XNewRef(slot(request, requests.app))};
        Owned config{app.object ? PyObject_GetAttrString(app.object, "config") : nullptr};
        Owned value{config.object ? PyObject_GetAttrString(config.object, "HTTP_AUTO_HEAD") : nullptr};
        automatic = value.object ? PyObject_IsTrue(value.object) : -1;
        if (automatic < 0) {
            if (!PyErr_Occurred()) PyErr_SetString(PyExc_AttributeError, "app");
            return nullptr;
        }
    }
    Search search(*table, method, host.object, path);
    Owned handler{nullptr};
    const auto found = look(search, *table, method, automatic != 0, &handler.object);
    if (found == Found::error) return left_to_python();
    if (found == Found::refused) Py_RETURN_NONE;
    if (found == Found::no) {
        Owned message{PyUnicode_FromFormat("Requested URL %.*s not found", static_cast<int>(search.tried.size()),
                                           search.tried.data())};
        if (message.object) PyErr_SetObject(requests.not_found, message.object);
        return nullptr;
    }
    // The dict that the request was made with will do while it is empty and
    // nobody else has it.
    auto*& info = slot(request, requests.match_info);
    const bool fresh = info && PyDict_CheckExact(info) && !PyDict_GET_SIZE(info) && Py_REFCNT(info) == 1;
    Owned params{fresh ? Py_NewRef(info) : nullptr};
    auto* found_route = settle(search, found, &params.object);
    if (!found_route) return left_to_python();
    if (params.object != info) Py_XSETREF(info, Py_NewRef(params.object));
    Py_XSETREF(slot(request, requests.route), Py_NewRef(found_route));
    if (table->receive_body) receive_body(request, found_route, handler.object);
    return std::exchange(handler.object, nullptr);
}

// ---- from oldman_server.native.routes ----
inline std::string read_text(PyObject* value) {
    Py_ssize_t size;
    const char* data = PyUnicode_AsUTF8AndSize(value, &size);
    if (!data) throw std::invalid_argument("not text");
    return {data, static_cast<std::size_t>(size)};
}
template <class... Out>
void read(PyObject* value, const char* format, Out... out) {
    if (!PyArg_ParseTuple(value, format, out...)) throw std::invalid_argument("not as routes.py writes it");
}
template <class Each>
void each(PyObject* list, Each each) {
    if (!PyList_Check(list)) throw std::invalid_argument("not a list");
    for (Py_ssize_t i = 0; i < PyList_GET_SIZE(list); ++i) each(PyList_GET_ITEM(list, i));
}
inline PyObject* held(Table& table, PyObject* value) { return value == Py_None ? nullptr : table.hold(value); }
inline Route read_route(Table& table, PyObject* value) {
    auto* type = Py_TYPE(value);
    return {table.hold(value), type->tp_getattro == PyObject_GenericGetAttr ? slot_of(type, "handler") : -1};
}
// (kind, cast)
inline Type read_type(Table& table, PyObject* value) {
    int kind;
    PyObject* cast;
    read(value, "iO", &kind, &cast);
    Type type{static_cast<Type::Kind>(kind), held(table, cast)};
    if (type.kind == Type::uuid) {
        // Made as here, one has to be what the class itself makes.
        constexpr std::string_view text = "12345678-1234-5678-1234-56781234567f";
        auto* made = uuid(text, type.cast);
        PyErr_Clear();
        auto* right = PyObject_CallFunction(type.cast, "s", text.data());
        const bool same = made && right && Py_TYPE(made) == Py_TYPE(right) &&
                          PyObject_RichCompareBool(made, right, Py_EQ) == 1;
        Py_XDECREF(made);
        Py_XDECREF(right);
        PyErr_Clear();
        if (!same) type.kind = Type::call;
    }
    return type;
}
inline std::size_t segment_of(Py_ssize_t value) {
    if (value < 0 || value >= static_cast<Py_ssize_t>(most_segments)) throw std::invalid_argument("a long route");
    return static_cast<std::size_t>(value);
}
inline std::vector<std::string> read_texts(PyObject* list) {
    std::vector<std::string> out;
    each(list, [&](PyObject* text) { out.push_back(read_text(text)); });
    return out;
}
// ([limit, ...], [whole, ...], [choice, ...], hosted)
inline Group read_group(Table& table, PyObject* value) {
    PyObject *limits, *wholes, *choices;
    int hosted;
    read(value, "OOOp", &limits, &wholes, &choices, &hosted);
    Group group;
    group.hosted = hosted != 0;
    each(limits, [&](PyObject* item) {
        Py_ssize_t segment;
        int dots;
        PyObject *extensions, *stem, *asks;
        read(item, "niOOO", &segment, &dots, &extensions, &stem, &asks);
        group.limits.push_back(
            {segment_of(segment), dots, read_texts(extensions), read_type(table, stem), held(table, asks)});
    });
    each(wholes, [&](PyObject* item) {
        PyObject *items, *pattern, *values, *owns;
        read(item, "OOOO", &items, &pattern, &values, &owns);
        Whole whole{nullptr, table.hold(pattern), {}, {}};
        each(values, [&](PyObject* one) {
            Py_ssize_t segment, number;
            PyObject* type;
            int kept;
            read(one, "nnOp", &segment, &number, &type, &kept);
            whole.values.push_back({segment_of(segment), number, read_type(table, type), kept != 0});
        });
        if (whole.values.size() > expression::most_values) throw std::invalid_argument("a long route");
        each(owns, [&](PyObject* one) {
            Py_ssize_t index;
            PyObject* own;
            read(one, "nO", &index, &own);
            if (index < 0 || static_cast<std::size_t>(index) >= whole.values.size())
                throw std::invalid_argument("no such value");
            whole.owns.emplace_back(static_cast<std::size_t>(index), table.hold(own));
        });
        if (items != Py_None) {
            auto native = std::make_unique<expression::Expression>();
            try {
                expression::Builder(*native, items);
                whole.native = std::move(native);
            } catch (const std::length_error&) {
            }
        }
        group.wholes.push_back(std::move(whole));
    });
    each(choices, [&](PyObject* item) {
        PyObject *route, *methods, *params, *host;
        int unquote, exact, cached;
        read(item, "OOOpppO", &route, &methods, &params, &unquote, &exact, &cached, &host);
        Choice choice{read_route(table, route), read_texts(methods), {}, unquote != 0, exact != 0, cached != 0,
                      held(table, host)};
        each(params, [&](PyObject* one) {
            PyObject *name, *stem, *process;
            Py_ssize_t segment;
            int dots;
            read(one, "UniOO", &name, &segment, &dots, &stem, &process);
            choice.params.push_back(
                {table.hold(name), segment_of(segment), dots, read_type(table, stem), table.hold(process)});
        });
        for (const auto& method : choice.methods) table.add(method);
        (choice.cached ? group.cached : group.uncached) = true;
        group.choices.push_back(std::move(choice));
    });
    if (group.choices.empty()) throw std::invalid_argument("a group without routes");
    return group;
}
// (type, part, [group, ...], [node, ...])
inline Node read_node(Table& table, PyObject* value, std::size_t depth) {
    PyObject *type, *part, *groups, *children;
    read(value, "OUOO", &type, &part, &groups, &children);
    Node node;
    node.type = read_type(table, type);
    node.part = read_text(part);
    if (depth > most_segments) throw std::invalid_argument("a long route");
    each(groups, [&](PyObject* group) {
        node.groups.push_back(read_group(table, group));
        node.cached |= node.groups.back().cached;
        node.uncached |= node.groups.back().uncached;
        table.depth = std::max(table.depth, depth);
    });
    each(children, [&](PyObject* child) { node.children.push_back(read_node(table, child, depth + 1)); });
    for (std::size_t i = 0; i < node.children.size(); ++i) {
        node.cached |= node.children[i].cached;
        node.uncached |= node.children[i].uncached;
        if (node.children[i].type.kind != Type::literal) node.typed.push_back(i);
    }
    if (node.children.size() - node.typed.size() > 8)  // fewer are compared sooner
        for (std::size_t i = 0; i < node.children.size(); ++i)
            if (node.children[i].type.kind == Type::literal) node.texts.emplace(node.children[i].part, i);
    return node;
}
// Routes({path: [(method, route, exact), ...]}, node, [group, ...], empty_ends, unquote, cache_size, {host, ...})
inline PyObject* make(PyTypeObject* type, PyObject* args, PyObject*) {
    PyObject *paths, *root, *wholes, *unquote, *hosts;
    Py_ssize_t empty_ends, cache_size;
    int receive_body;
    if (!PyArg_ParseTuple(args, "O!OOnOnO!p:Routes", &PyDict_Type, &paths, &root, &wholes, &empty_ends, &unquote,
                          &cache_size, &PyFrozenSet_Type, &hosts, &receive_body))
        return nullptr;
    if (!PyDateTimeAPI) PyDateTime_IMPORT;
    if (!PyDateTimeAPI) return nullptr;
    auto* self = reinterpret_cast<TableObject*>(type->tp_alloc(type, 0));
    if (!self) return nullptr;
    try {
        auto table = std::make_unique<Table>();
        table->empty_ends = static_cast<std::size_t>(std::max<Py_ssize_t>(empty_ends, 0));
        table->receive_body = receive_body != 0;
        table->unquote = table->hold(unquote);
        table->hosts = table->hold(hosts);
        table->cache.size = static_cast<std::size_t>(std::max<Py_ssize_t>(cache_size, 0));
        PyObject *path, *methods;
        for (Py_ssize_t at = 0; PyDict_Next(paths, &at, &path, &methods);) {
            auto& known = table->paths[read_text(path)];
            each(methods, [&](PyObject* item) {
                PyObject *method, *route;
                int exact;
                read(item, "UOp", &method, &route, &exact);
                known.push_back({read_text(method), read_route(*table, route), exact != 0});
                table->add(known.back().method);
            });
        }
        table->root = read_node(*table, root, 0);
        each(wholes, [&](PyObject* group) { table->wholes.push_back(read_group(*table, group)); });
        self->table = table.release();
    } catch (const std::exception& error) {
        if (!PyErr_Occurred()) PyErr_SetString(PyExc_ValueError, error.what());
        Py_DECREF(self);
        return nullptr;
    }
    return reinterpret_cast<PyObject*>(self);
}
inline int traverse(PyObject* self, visitproc visit, void* arg) {
    Py_VISIT(Py_TYPE(self));
    const auto* table = reinterpret_cast<TableObject*>(self)->table;
    if (!table) return 0;
    for (auto* object : table->held) Py_VISIT(object);
    return table->cache.visit(visit, arg);
}
inline int clear(PyObject* self) {
    delete std::exchange(reinterpret_cast<TableObject*>(self)->table, nullptr);
    return 0;
}
inline void dealloc(PyObject* self) {
    auto* type = Py_TYPE(self);
    PyObject_GC_UnTrack(self);
    clear(self);
    type->tp_free(self);
    Py_DECREF(type);
}
inline PyObject* make_type(const char* name) {
    static PyMethodDef methods[] = {
        {"get", reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(get)), METH_FASTCALL, nullptr},
        {"route", route, METH_O, nullptr},
        {nullptr, nullptr, 0, nullptr},
    };
    static PyType_Slot slots[] = {
        {Py_tp_new, reinterpret_cast<void*>(make)},
        {Py_tp_dealloc, reinterpret_cast<void*>(dealloc)},
        {Py_tp_traverse, reinterpret_cast<void*>(traverse)},
        {Py_tp_clear, reinterpret_cast<void*>(clear)},
        {Py_tp_methods, methods},
        {0, nullptr},
    };
    static PyType_Spec spec = {name, static_cast<int>(sizeof(TableObject)), 0,
                               Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC, slots};
    return PyType_FromSpec(&spec);
}
}  // namespace probe::routes
