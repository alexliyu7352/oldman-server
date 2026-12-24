#pragma once
#include <Python.h>
#include <algorithm>
#include <memory>
#include <stdexcept>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

// The routes of a finalized router as oldman_server.native.routes describes
// them, matched as the router's generated find_route and BaseRouter.resolve do:
// the static paths, then the tree of segments, depth first, then the routes
// with a <name:path>. A request for a URL not seen before then needs no Python
// to find its route. get() answers only with a route; anything else (no match,
// a method the route lacks, what only Python matches or decodes) is None, and
// the Python router decides.
namespace probe::routes {
struct Param {
    PyObject* name;
    size_t segment;
    int dots;  // in the extension of a file name; -1: not a file name
};
struct Choice {
    PyObject* route;
    std::vector<std::string> methods;
    std::vector<Param> params;
    bool unquote;
};
// Routes of the same segments: a path that meets the limits is for one of
// `choices`; there are none where only the Python router tells.
struct Group {
    // What the declaration asks of a segment beyond its type's cast: a file
    // name's extension, of so many dots, to be one of these; or, in a route
    // that is matched by an expression, what the type's own says: a number in
    // decimal digits; small letters and digits after a file name's last dot.
    struct Limit {
        size_t segment;
        enum Kind { extension, number, name } kind;
        int dots;
        std::vector<std::string> extensions;
    };
    std::vector<Limit> limits;
    std::vector<Choice> choices;
};
struct Node {
    // How it takes a segment: equal to `part`; not empty; any; a decimal
    // number; a file name with an extension; or what `type` returns, unless
    // that raises ValueError.
    enum Kind { literal, text, any, integer, file, cast } kind = literal;
    std::string part;
    PyObject* type = nullptr;  // integer, cast: the callable
    std::vector<Node> children;
    std::vector<Group> groups;  // of the paths that end here
};
// Routes with one <name:path>, the `spanning`th of `parts`: it takes what the
// others leave, a segment or more. Without choices in the group `parts` are
// only those before what the Python router has to match.
struct Spanning {
    std::vector<Node> parts;
    size_t spanning;
    Group group;
};
struct Hash {
    using is_transparent = void;
    size_t operator()(std::string_view value) const { return std::hash<std::string_view>{}(value); }
};
struct Table {
    std::vector<PyObject*> held;  // every object the rest points to
    std::unordered_map<std::string, std::vector<Choice>, Hash, std::equal_to<>> paths;
    Node root;
    std::vector<Spanning> spanning;
    ~Table() {
        for (auto* object : held) Py_DECREF(object);
    }
    PyObject* hold(PyObject* object) {
        held.push_back(Py_NewRef(object));
        return object;
    }
};
struct TableObject {
    PyObject_HEAD
    Table* table;
};

constexpr size_t most_segments = 32;
struct Match {
    // Set as they are added: clearing all of it takes as long as a match.
    union {
        std::string_view segments[most_segments];
    };
    PyObject* values[most_segments];  // what a cast returned
    size_t count = 0;
    Match() {}
    void add(std::string_view segment) {
        values[count] = nullptr;
        std::construct_at(&segments[count++], segment);
    }
    void clear() {
        while (count) Py_CLEAR(values[--count]);
    }
    ~Match() { clear(); }
};
enum class Found { no, yes, error };

inline bool digits(std::string_view text) {
    if (text.empty() || text.size() > 18) return false;
    for (char c : text)
        if (c < '0' || c > '9') return false;
    return true;
}
inline bool letters(std::string_view text) {  // int() refuses it
    for (char c : text)
        if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')) return true;
    return text.empty();
}
// Where the extension with so many dots begins, after its own; npos without
// one, or a name before it.
inline size_t extension(std::string_view text, int dots) {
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
inline bool meets(const Group::Limit& limit, std::string_view text) {
    if (limit.kind == Group::Limit::number) {
        if (!text.empty() && text.front() == '-') text.remove_prefix(1);
        return !text.empty() && std::all_of(text.begin(), text.end(), [](char c) { return c >= '0' && c <= '9'; });
    }
    const auto at = extension(text, limit.dots);
    if (at == text.npos) return false;
    text.remove_prefix(at);
    if (limit.kind == Group::Limit::name)
        return std::all_of(text.begin(), text.end(),
                           [](char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'z'); });
    return std::find(limit.extensions.begin(), limit.extensions.end(), text) != limit.extensions.end();
}
inline Found take(const Node& node, Match& match, size_t depth) {
    const auto segment = match.segments[depth];
    Py_CLEAR(match.values[depth]);
    switch (node.kind) {
    case Node::literal: return segment == node.part ? Found::yes : Found::no;
    case Node::text: return segment.empty() ? Found::no : Found::yes;
    case Node::any: return Found::yes;
    case Node::integer:
        if (digits(segment)) {
            long long value = 0;
            for (char c : segment) value = value * 10 + (c - '0');
            match.values[depth] = PyLong_FromLongLong(value);
            return match.values[depth] ? Found::yes : Found::error;
        }
        if (letters(segment)) return Found::no;
        break;  // "-1", "1_000", ...
    case Node::file: return file(segment) ? Found::yes : Found::no;
    case Node::cast: break;
    }
    auto* argument = PyUnicode_DecodeASCII(segment.data(), static_cast<Py_ssize_t>(segment.size()), nullptr);
    if (!argument) return Found::error;
    match.values[depth] = PyObject_CallOneArg(node.type, argument);
    Py_DECREF(argument);
    if (match.values[depth]) return Found::yes;
    if (!PyErr_ExceptionMatches(PyExc_ValueError)) return Found::error;
    PyErr_Clear();
    return Found::no;
}
inline Found end_at(const Group& group, const Match& match, const Group*& end) {
    for (const auto& limit : group.limits)
        if (!meets(limit, match.segments[limit.segment])) return Found::no;
    end = &group;
    return Found::yes;
}
inline Found find(const Node& node, Match& match, size_t depth, const Group*& end) {
    if (depth == match.count) return Found::no;
    const bool last = depth + 1 == match.count;
    for (const auto& child : node.children) {
        if (last ? child.groups.empty() : child.children.empty()) continue;
        // Most are another fixed text: told without the call.
        if (child.kind == Node::literal && match.segments[depth] != child.part) continue;
        auto found = take(child, match, depth);
        if (found == Found::yes && last) {
            found = Found::no;
            for (const auto& group : child.groups)
                if (found = end_at(group, match, end); found != Found::no) break;
        } else if (found == Found::yes) {
            found = find(child, match, depth + 1, end);
        }
        if (found != Found::no) return found;
    }
    return Found::no;
}
// `match`: the path's segments. `bound`: those of the route, one of them as
// many of the path's as the others leave.
inline Found find(const Spanning& route, const Match& match, Match& bound, const Group*& end) {
    const auto& parts = route.parts;
    bound.clear();
    if (match.count < parts.size()) return Found::no;
    const auto more = match.count - parts.size();  // that the spanning one takes
    for (size_t i = 0; i < parts.size(); ++i) {
        auto segment = match.segments[i > route.spanning ? i + more : i];
        if (i == route.spanning) {
            const auto last = match.segments[i + more];
            segment = {segment.data(), static_cast<size_t>(last.data() + last.size() - segment.data())};
        }
        bound.add(segment);
        if (const auto found = take(parts[i], bound, i); found != Found::yes) return found;
    }
    return end_at(route.group, bound, end);
}
inline const Choice* choose(const std::vector<Choice>& choices, std::string_view method) {
    for (const auto& choice : choices)
        for (const auto& known : choice.methods)
            if (known == method) return &choice;
    return nullptr;
}

// table.get(path, method): (route, route.handler, params), or None.
inline PyObject* get(PyObject* self, PyObject* const* args, Py_ssize_t count) {
    const auto* table = reinterpret_cast<TableObject*>(self)->table;
    if (count != 2 || !PyUnicode_Check(args[1])) {
        PyErr_SetString(PyExc_TypeError, "get(path, method)");
        return nullptr;
    }
    Py_ssize_t size;
    const char* name = PyUnicode_AsUTF8AndSize(args[1], &size);
    if (!name) return nullptr;
    const std::string_view method(name, static_cast<size_t>(size));
    if (!PyBytes_CheckExact(args[0]) || !table) Py_RETURN_NONE;
    const std::string_view path(PyBytes_AS_STRING(args[0]), static_cast<size_t>(PyBytes_GET_SIZE(args[0])));
    bool quoted = false;
    for (char c : path) {
        // (A line feed is not in a <name:path>, and could be after its end.)
        if (static_cast<signed char>(c) < 0 || c == '\n') Py_RETURN_NONE;
        quoted |= c == '%';
    }
    if (path.empty() || path.front() != '/') Py_RETURN_NONE;
    Match match, bound;
    const Match* taken = &match;
    const Choice* choice;
    if (const auto known = table->paths.find(path); known != table->paths.end()) {
        choice = choose(known->second, method);
    } else {
        for (size_t start = 1; start <= path.size();) {
            if (match.count == most_segments) Py_RETURN_NONE;
            const auto stop = std::min(path.find('/', start), path.size());
            match.add(path.substr(start, stop - start));
            start = stop + 1;
        }
        const Group* end = nullptr;
        auto found = find(table->root, match, 0, end);
        for (const auto& route : table->spanning) {
            if (found != Found::no) break;
            taken = &bound;
            found = find(route, match, bound, end);
        }
        if (found == Found::error) return nullptr;
        if (found == Found::no) Py_RETURN_NONE;
        choice = choose(end->choices, method);
        if (choice && choice->unquote) {  // text values are decoded
            for (size_t i = 0; i < taken->count; ++i) quoted |= taken->values[i] && PyUnicode_Check(taken->values[i]);
            if (quoted) Py_RETURN_NONE;
        }
    }
    if (!choice) Py_RETURN_NONE;
    static PyObject* const handler_name = PyUnicode_InternFromString("handler");
    auto* params = PyDict_New();
    auto* handler = params ? PyObject_GetAttr(choice->route, handler_name) : nullptr;
    auto* result = handler ? PyTuple_New(3) : nullptr;
    if (!result) {
        Py_XDECREF(params);
        Py_XDECREF(handler);
        return nullptr;
    }
    PyTuple_SET_ITEM(result, 0, Py_NewRef(choice->route));
    PyTuple_SET_ITEM(result, 1, handler);
    PyTuple_SET_ITEM(result, 2, params);
    static PyObject* const extension_name = PyUnicode_InternFromString("ext");
    const auto store = [params](PyObject* key, PyObject* value) {
        const int stored = value ? PyDict_SetItem(params, key, value) : -1;
        Py_XDECREF(value);
        return stored == 0;
    };
    const auto string = [](std::string_view text) {
        return PyUnicode_DecodeASCII(text.data(), static_cast<Py_ssize_t>(text.size()), nullptr);
    };
    for (const auto& [key, segment, dots] : choice->params) {
        const auto text = taken->segments[segment];
        bool stored;
        if (dots >= 0) {
            const auto at = extension(text, dots);
            if (at == text.npos) {  // not taken as a file name: a table that is wrong
                Py_DECREF(result);
                Py_RETURN_NONE;
            }
            stored = store(key, string(text.substr(0, at - 1))) && store(extension_name, string(text.substr(at)));
        } else {
            auto* value = Py_XNewRef(taken->values[segment]);
            stored = store(key, value ? value : string(text));
        }
        if (!stored) {
            Py_DECREF(result);
            return nullptr;
        }
    }
    return result;
}

inline std::string ascii(PyObject* value) {
    Py_ssize_t size;
    const char* data = PyUnicode_AsUTF8AndSize(value, &size);
    if (!data) throw std::invalid_argument("not text");
    return {data, static_cast<size_t>(size)};
}
// [(route, methods, ((name, segment, dots), ...), unquote), ...]
inline std::vector<Choice> read_choices(Table& table, PyObject* list) {
    std::vector<Choice> out;
    for (Py_ssize_t i = 0; i < PyList_Size(list); ++i) {
        PyObject *route, *methods, *params;
        int unquote;
        if (!PyArg_ParseTuple(PyList_GetItem(list, i), "OO!O!p", &route, &PyTuple_Type, &methods, &PyTuple_Type,
                              &params, &unquote))
            throw std::invalid_argument("not a route");
        Choice choice{table.hold(route), {}, {}, unquote != 0};
        for (Py_ssize_t m = 0; m < PyTuple_GET_SIZE(methods); ++m)
            choice.methods.push_back(ascii(PyTuple_GET_ITEM(methods, m)));
        for (Py_ssize_t p = 0; p < PyTuple_GET_SIZE(params); ++p) {
            PyObject* name;
            Py_ssize_t segment;
            int dots;
            if (!PyArg_ParseTuple(PyTuple_GET_ITEM(params, p), "O!ni", &PyUnicode_Type, &name, &segment, &dots))
                throw std::invalid_argument("not a parameter");
            choice.params.push_back({table.hold(name), static_cast<size_t>(segment), dots});
        }
        out.push_back(std::move(choice));
    }
    return out;
}
// ([(segment, kind, dots, (extension, ...)), ...], choices)
inline Group read_group(Table& table, PyObject* value) {
    PyObject *limits, *choices;
    if (!PyArg_ParseTuple(value, "O!O!", &PyList_Type, &limits, &PyList_Type, &choices))
        throw std::invalid_argument("not a group");
    Group group;
    for (Py_ssize_t i = 0; i < PyList_GET_SIZE(limits); ++i) {
        Py_ssize_t segment;
        int kind, dots;
        PyObject* extensions;
        if (!PyArg_ParseTuple(PyList_GET_ITEM(limits, i), "niiO!", &segment, &kind, &dots, &PyTuple_Type, &extensions))
            throw std::invalid_argument("not a limit");
        Group::Limit limit{static_cast<size_t>(segment), static_cast<Group::Limit::Kind>(kind), dots, {}};
        for (Py_ssize_t e = 0; e < PyTuple_GET_SIZE(extensions); ++e)
            limit.extensions.push_back(ascii(PyTuple_GET_ITEM(extensions, e)));
        group.limits.push_back(std::move(limit));
    }
    group.choices = read_choices(table, choices);
    return group;
}
// (kind, part, type, groups, children)
inline Node read_node(Table& table, PyObject* value) {
    int kind;
    PyObject *part, *type, *groups, *children;
    if (!PyArg_ParseTuple(value, "iUOO!O!", &kind, &part, &type, &PyList_Type, &groups, &PyList_Type, &children))
        throw std::invalid_argument("not a node");
    Node node;
    node.kind = static_cast<Node::Kind>(kind);
    node.part = ascii(part);
    if (type != Py_None) node.type = table.hold(type);
    for (Py_ssize_t i = 0; i < PyList_GET_SIZE(groups); ++i)
        node.groups.push_back(read_group(table, PyList_GET_ITEM(groups, i)));
    for (Py_ssize_t i = 0; i < PyList_GET_SIZE(children); ++i)
        node.children.push_back(read_node(table, PyList_GET_ITEM(children, i)));
    return node;
}
// ([node, ...], which of them spans, group)
inline Spanning read_spanning(Table& table, PyObject* value) {
    PyObject *parts, *group;
    Py_ssize_t spanning;
    if (!PyArg_ParseTuple(value, "O!nO", &PyList_Type, &parts, &spanning, &group))
        throw std::invalid_argument("not a route with a path");
    Spanning route{{}, static_cast<size_t>(spanning), read_group(table, group)};
    for (Py_ssize_t i = 0; i < PyList_GET_SIZE(parts); ++i)
        route.parts.push_back(read_node(table, PyList_GET_ITEM(parts, i)));
    return route;
}
// Routes({path: choices}, node, [route with a path, ...])
inline PyObject* make(PyTypeObject* type, PyObject* args, PyObject*) {
    PyObject *paths, *root, *spanning;
    if (!PyArg_ParseTuple(args, "O!OO!:Routes", &PyDict_Type, &paths, &root, &PyList_Type, &spanning)) return nullptr;
    auto* self = reinterpret_cast<TableObject*>(type->tp_alloc(type, 0));
    if (!self) return nullptr;
    try {
        auto table = std::make_unique<Table>();
        PyObject *path, *choices;
        for (Py_ssize_t at = 0; PyDict_Next(paths, &at, &path, &choices);)
            table->paths.emplace(ascii(path), read_choices(*table, choices));
        table->root = read_node(*table, root);
        for (Py_ssize_t i = 0; i < PyList_GET_SIZE(spanning); ++i)
            table->spanning.push_back(read_spanning(*table, PyList_GET_ITEM(spanning, i)));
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
    if (const auto* table = reinterpret_cast<TableObject*>(self)->table)
        for (auto* object : table->held) Py_VISIT(object);
    return 0;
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
