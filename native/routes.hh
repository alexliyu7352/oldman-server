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
// the static paths, then the tree of segments, depth first. A request for a
// URL not seen before then needs no Python to find its route. get() answers
// only with a route; anything else (no match, a method the route lacks, what
// only Python matches or decodes) is None, and the Python router decides.
namespace probe::routes {
struct Choice {
    PyObject* route;
    std::vector<std::string> methods;
    std::vector<std::pair<PyObject*, size_t>> params;  // name, segment
    bool unquote;
};
struct Node {
    // How it takes a segment: equal to `text`; not empty; any; a decimal
    // number; or what `cast` returns, unless that raises ValueError.
    enum Kind { literal, text, any, integer, cast } kind = literal;
    std::string part;
    PyObject* type = nullptr;  // integer, cast: the callable
    std::vector<Node> children;
    bool ends = false;  // a path may end here: at one of `choices`, or,
    bool python = false;  // with this, where only the Python router tells
    std::vector<Choice> choices;
};
struct Hash {
    using is_transparent = void;
    size_t operator()(std::string_view value) const { return std::hash<std::string_view>{}(value); }
};
struct Table {
    std::vector<PyObject*> held;  // every object the rest points to
    std::unordered_map<std::string, std::vector<Choice>, Hash, std::equal_to<>> paths;
    Node root;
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
    std::string_view segments[most_segments];
    PyObject* values[most_segments] = {};  // what a cast returned
    size_t count = 0;
    ~Match() {
        for (size_t i = 0; i < count; ++i) Py_XDECREF(values[i]);
    }
};
enum class Found { no, yes, python, error };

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
        [[fallthrough]];  // "-1", "1_000", ...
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
inline Found find(const Node& node, Match& match, size_t depth, const Node*& end) {
    if (depth == match.count) return Found::no;
    const bool last = depth + 1 == match.count;
    for (const auto& child : node.children) {
        if (last ? !child.ends : child.children.empty()) continue;
        auto found = take(child, match, depth);
        if (found == Found::yes && last) {
            end = &child;
            return child.python ? Found::python : Found::yes;
        }
        if (found == Found::yes) found = find(child, match, depth + 1, end);
        if (found != Found::no) return found;
    }
    return Found::no;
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
        if (static_cast<signed char>(c) < 0) Py_RETURN_NONE;
        quoted |= c == '%';
    }
    if (path.empty() || path.front() != '/') Py_RETURN_NONE;
    Match match;
    const Choice* choice;
    if (const auto known = table->paths.find(path); known != table->paths.end()) {
        choice = choose(known->second, method);
    } else {
        for (size_t start = 1; start <= path.size();) {
            if (match.count == most_segments) Py_RETURN_NONE;
            const auto stop = std::min(path.find('/', start), path.size());
            match.segments[match.count++] = path.substr(start, stop - start);
            start = stop + 1;
        }
        const Node* end = nullptr;
        const auto found = find(table->root, match, 0, end);
        if (found == Found::error) return nullptr;
        if (found != Found::yes) Py_RETURN_NONE;
        choice = choose(end->choices, method);
        if (choice && choice->unquote) {  // text values are decoded
            for (size_t i = 0; i < match.count; ++i) quoted |= match.values[i] && PyUnicode_Check(match.values[i]);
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
    for (const auto& [key, segment] : choice->params) {
        auto* value = Py_XNewRef(match.values[segment]);
        if (!value) {
            const auto text = match.segments[segment];
            value = PyUnicode_DecodeASCII(text.data(), static_cast<Py_ssize_t>(text.size()), nullptr);
        }
        const int stored = value ? PyDict_SetItem(params, key, value) : -1;
        Py_XDECREF(value);
        if (stored < 0) {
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
// [(route, methods, ((name, segment), ...), unquote), ...]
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
            if (!PyArg_ParseTuple(PyTuple_GET_ITEM(params, p), "O!n", &PyUnicode_Type, &name, &segment))
                throw std::invalid_argument("not a parameter");
            choice.params.emplace_back(table.hold(name), static_cast<size_t>(segment));
        }
        out.push_back(std::move(choice));
    }
    return out;
}
// (kind, part, type, choices or None, children); choices is False where only
// the Python router tells.
inline Node read_node(Table& table, PyObject* value) {
    int kind;
    PyObject *part, *type, *choices, *children;
    if (!PyArg_ParseTuple(value, "iUOOO!", &kind, &part, &type, &choices, &PyList_Type, &children))
        throw std::invalid_argument("not a node");
    Node node;
    node.kind = static_cast<Node::Kind>(kind);
    node.part = ascii(part);
    if (type != Py_None) node.type = table.hold(type);
    node.ends = choices != Py_None;
    node.python = choices == Py_False;
    if (PyList_Check(choices)) node.choices = read_choices(table, choices);
    for (Py_ssize_t i = 0; i < PyList_GET_SIZE(children); ++i)
        node.children.push_back(read_node(table, PyList_GET_ITEM(children, i)));
    return node;
}
// Routes({path: choices}, node)
inline PyObject* make(PyTypeObject* type, PyObject* args, PyObject*) {
    PyObject *paths, *root;
    if (!PyArg_ParseTuple(args, "O!O:Routes", &PyDict_Type, &paths, &root)) return nullptr;
    auto* self = reinterpret_cast<TableObject*>(type->tp_alloc(type, 0));
    if (!self) return nullptr;
    try {
        auto table = std::make_unique<Table>();
        PyObject *path, *choices;
        for (Py_ssize_t at = 0; PyDict_Next(paths, &at, &path, &choices);)
            table->paths.emplace(ascii(path), read_choices(*table, choices));
        table->root = read_node(*table, root);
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
