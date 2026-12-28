// A stretch of a template's output with values in it, written in one go: Segment.
//
//     row = Segment(("<tr><td>", "</td><td>", "</td></tr>"), ("id", "name"), Markup, escape, environment.undefined)
//     row(user, user)      -> '<tr><td>1</td><td>Ann &amp; Bob</td></tr>'
//     row.rows(users)      -> that for every one of them
//
// The values are fetched and converted first, one after the other; then the text is
// allocated once and written, and no Python code runs meanwhile. A value that has to be
// awaited ends the call with a Pending, which goes on from there. Text, errors, and what
// the values are asked for and when are those of the code that Jinja generates for an
// asynchronous environment. (The interface: src/oldman_server/segment.pyi.)
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <frameobject.h>
#include <structmember.h>

#include <charconv>
#include <cstdint>
#include <cstring>
#include <new>
#include <utility>

namespace {

PyObject* isawaitable = nullptr;  // inspect.isawaitable
PyTypeObject* pending_type = nullptr;
PyObject* obj_and_name = nullptr;  // ("obj", "name")

// A reference held.
class Owned {
public:
    Owned() = default;
    explicit Owned(PyObject* object) : object_(object) {}
    Owned(Owned&& other) noexcept : object_(std::exchange(other.object_, nullptr)) {}
    Owned& operator=(Owned&& other) noexcept {
        PyObject* before = std::exchange(object_, std::exchange(other.object_, nullptr));
        Py_XDECREF(before);
        return *this;
    }
    ~Owned() { Py_XDECREF(object_); }
    PyObject* get() const { return object_; }
    PyObject* release() { return std::exchange(object_, nullptr); }
    explicit operator bool() const { return object_ != nullptr; }

private:
    PyObject* object_ = nullptr;
};

// ---- What a value becomes ----

// Whether one of these eight is escaped: & and ' differ in a bit, as < and > do.
// (Eight, so that the compiler does it at once.)
template <typename Unit>
bool any_escaped(const Unit* text) {
    Unit any = 0;
    for (int i = 0; i < 8; ++i)
        any |= static_cast<Unit>(((text[i] | 1) == '\'') | ((text[i] | 2) == '>') | (text[i] == '"'));
    return any;
}

// By how much the text grows when it is escaped, as MarkupSafe does.
template <typename Unit>
Py_ssize_t grows(const Unit* text, Py_ssize_t length) {
    Py_ssize_t i = 0, more = 0;
    while (i + 8 <= length && !any_escaped(text + i)) i += 8;
    if (i + 8 > length && length >= 8 && !any_escaped(text + length - 8)) return 0;
    for (; i < length; ++i) switch (text[i]) {
        case '&': case '\'': case '"': more += 4; break;
        case '<': case '>': more += 3;
    }
    return more;
}

Py_ssize_t grows(PyObject* text) {
    const Py_ssize_t length = PyUnicode_GET_LENGTH(text);
    switch (PyUnicode_KIND(text)) {
        case PyUnicode_1BYTE_KIND: return grows(PyUnicode_1BYTE_DATA(text), length);
        case PyUnicode_2BYTE_KIND: return grows(PyUnicode_2BYTE_DATA(text), length);
        default: return grows(PyUnicode_4BYTE_DATA(text), length);
    }
}

// One value, ready to be written.
struct Value {
    enum Kind : uint8_t { copied, escaped, decimal } kind;
    union {
        PyObject* text;  // held
        char digits[15];
    };
    Py_ssize_t length;  // as written
};

class Values {
public:
    Values() = default;
    Values(Values&& other) noexcept : count_(other.count_), capacity_(other.capacity_) {
        if (other.items_ == other.few_) std::memcpy(few_, other.few_, sizeof(Value) * count_);
        else items_ = std::exchange(other.items_, other.few_);
        other.count_ = 0;
    }
    ~Values() {
        while (count_) {
            const Value& value = items_[--count_];
            if (value.kind != Value::decimal) Py_DECREF(value.text);
        }
        if (items_ != few_) PyMem_Free(items_);
    }
    // Room for one more; null with an exception.
    Value* add() {
        if (count_ == capacity_ && !grow()) return nullptr;
        return &items_[count_++];
    }
    Py_ssize_t count() const { return count_; }
    const Value& operator[](Py_ssize_t i) const { return items_[i]; }

private:
    bool grow() {
        auto* more = static_cast<Value*>(PyMem_Malloc(sizeof(Value) * static_cast<size_t>(capacity_) * 2));
        if (!more) return PyErr_NoMemory(), false;
        std::memcpy(more, items_, sizeof(Value) * static_cast<size_t>(count_));
        if (items_ != few_) PyMem_Free(items_);
        items_ = more;
        capacity_ *= 2;
        return true;
    }
    Value few_[16];
    Value* items_ = few_;
    Py_ssize_t count_ = 0, capacity_ = 16;
};

// ---- Segment ----

struct Segment {
    PyObject_HEAD
    PyObject* pieces;  // tuple of str, one more than fields
    PyObject* fields;  // tuple: the name to take from an argument, or None for the argument itself
    PyObject *markup, *escape, *undefined;
    PyObject* lines;  // tuple of int, one for each field, or null
    Py_ssize_t count;   // of fields
    Py_ssize_t length;  // of the pieces together
    Py_UCS4 highest;    // character of the pieces, as PyUnicode_New() takes it
    uint64_t methods;   // a bit for each field that dict has an attribute of that name for
    vectorcallfunc call;
};

// Where a call has got to.
struct Work {
    PyObject* const* arguments = nullptr;  // of a call, one for each field
    Owned rows, row;                       // of rows(): the iterator and what it gave last
    Py_ssize_t field = 0;                  // the next one
    Values values;
    Owned code, globals;  // once it waits, with lines: of the function that called,
    int line = 0;         // and where it was
};

enum class Outcome { done, waits, failed };

// getattr(from, name, nothing): 1 and the value, 0 without one, -1 with an exception.
int attribute(PyObject* from, PyObject* name, PyObject** value) {
#if PY_VERSION_HEX >= 0x030D0000
    return PyObject_GetOptionalAttr(from, name, value);
#else
    return _PyObject_LookupAttr(from, name, value);
#endif
}

// What Environment.getattr() of Jinja returns: the attribute, else the key, else an Undefined.
PyObject* fetch(const Segment* self, PyObject* from, Py_ssize_t field) {
    PyObject* name = PyTuple_GET_ITEM(self->fields, field);
    if (name == Py_None) return Py_NewRef(from);
    PyObject* value;
    if (PyDict_CheckExact(from) && !(self->methods >> field & 1)) {  // it has no such attribute
#if PY_VERSION_HEX >= 0x030D0000
        PyDict_GetItemRef(from, name, &value);
#else
        value = Py_XNewRef(PyDict_GetItemWithError(from, name));
#endif
    } else {
        if (attribute(from, name, &value)) return value;  // null with an exception
        value = PyObject_GetItem(from, name);
    }
    if (value) return value;
    if (PyErr_Occurred()) {
        if (!PyErr_ExceptionMatches(PyExc_LookupError) && !PyErr_ExceptionMatches(PyExc_TypeError)
            && !PyErr_ExceptionMatches(PyExc_AttributeError))
            return nullptr;
        PyErr_Clear();
    }
    PyObject* arguments[] = {nullptr, from, name};
    return PyObject_Vectorcall(self->undefined, arguments + 1, PY_VECTORCALL_ARGUMENTS_OFFSET, obj_and_name);
}

// Whether the value has to be awaited: inspect.isawaitable(), but for types that never are.
int awaited(PyObject* value) {
    auto* const type = Py_TYPE(value);
    for (auto* plain : {&PyBool_Type, Py_TYPE(Py_None), &PyFloat_Type, &PyList_Type, &PyDict_Type, &PyTuple_Type})
        if (type == plain) return 0;
    const Owned answer{PyObject_CallOneArg(isawaitable, value)};
    return answer ? PyObject_IsTrue(answer.get()) : -1;
}

// Adds the value to those to write; `ask`: unless it has to be awaited, and stays in `value`.
Outcome convert(const Segment* self, Work& work, Owned& value, bool ask) {
    PyObject* given = value.get();
    if (PyUnicode_CheckExact(given)) {
        auto* added = work.values.add();
        if (!added) return Outcome::failed;
        const Py_ssize_t more = grows(given);
        added->kind = more ? Value::escaped : Value::copied;
        added->length = PyUnicode_GET_LENGTH(given) + more;
        added->text = value.release();
        return Outcome::done;
    }
    if (PyLong_CheckExact(given)) {
        auto* number = reinterpret_cast<PyLongObject*>(given);
        if (PyUnstable_Long_IsCompact(number)) {  // of 30 bits at most
            auto* added = work.values.add();
            if (!added) return Outcome::failed;
            added->kind = Value::decimal;
            added->length = std::to_chars(added->digits, added->digits + sizeof added->digits,
                                          static_cast<int32_t>(PyUnstable_Long_CompactValue(number))).ptr - added->digits;
            return Outcome::done;
        }
        value = Owned{PyObject_Str(given)};
        if (!value) return Outcome::failed;
    } else if (!Py_IS_TYPE(given, reinterpret_cast<PyTypeObject*>(self->markup))) {
        if (const int waits = ask ? awaited(given) : 0) return waits < 0 ? Outcome::failed : Outcome::waits;
        value = Owned{PyObject_CallOneArg(self->escape, given)};
        if (!value) return Outcome::failed;
        if (!PyUnicode_Check(value.get())) {
            PyErr_Format(PyExc_TypeError, "Segment: escape() returned %.200s, not str", Py_TYPE(value.get())->tp_name);
            return Outcome::failed;
        }
    }
    auto* added = work.values.add();
    if (!added) return Outcome::failed;
    added->kind = Value::copied;
    added->length = PyUnicode_GET_LENGTH(value.get());
    added->text = value.release();
    return Outcome::done;
}

// Fetches and converts values, from where the work has got to, until all are there or one
// has to be awaited: that one is in `value` then.
Outcome collect(const Segment* self, Work& work, Owned& value) {
    for (;;) {
        if (work.rows && !work.row) {
            work.row = Owned{PyIter_Next(work.rows.get())};
            if (!work.row) return PyErr_Occurred() ? Outcome::failed : Outcome::done;
            work.field = 0;
        }
        while (work.field < self->count) {
            value = Owned{fetch(self, work.row ? work.row.get() : work.arguments[work.field], work.field)};
            ++work.field;
            if (!value) return Outcome::failed;
            // (Jinja waits for {{ row.name }}, but not for {{ row }}.)
            const bool named = PyTuple_GET_ITEM(self->fields, work.field - 1) != Py_None;
            const auto outcome = convert(self, work, value, named);
            if (outcome != Outcome::done) return outcome;
        }
        if (!work.rows) return Outcome::done;
        work.row = Owned{};
    }
}

// ---- Writing ----

template <typename Out, typename In>
Out* copy(Out* out, const In* in, Py_ssize_t length) {
    if constexpr (sizeof(Out) == sizeof(In)) std::memcpy(out, in, static_cast<size_t>(length) * sizeof(Out));
    else for (Py_ssize_t i = 0; i < length; ++i) out[i] = static_cast<Out>(in[i]);
    return out + length;
}

template <typename Out, typename In>
Out* escape(Out* out, const In* in, Py_ssize_t length) {
    const auto put = [&](const char* entity, Py_ssize_t size) { out = copy(out, entity, size); };
    for (Py_ssize_t i = 0; i < length; ++i) switch (in[i]) {
        case '&': put("&amp;", 5); break;
        case '<': put("&lt;", 4); break;
        case '>': put("&gt;", 4); break;
        case '\'': put("&#39;", 5); break;
        case '"': put("&#34;", 5); break;
        default: *out++ = static_cast<Out>(in[i]);
    }
    return out;
}

template <typename Out>
Out* write(Out* out, PyObject* text, bool escapes) {
    const Py_ssize_t length = PyUnicode_GET_LENGTH(text);
    const auto from = [&](const auto* in) { return escapes ? escape(out, in, length) : copy(out, in, length); };
    switch (PyUnicode_KIND(text)) {  // none is wider than the page
        case PyUnicode_1BYTE_KIND: return from(PyUnicode_1BYTE_DATA(text));
        case PyUnicode_2BYTE_KIND: return from(PyUnicode_2BYTE_DATA(text));
        default: return from(PyUnicode_4BYTE_DATA(text));
    }
}

template <typename Out>
void write_all(const Segment* self, const Values& values, Out* out) {
    for (Py_ssize_t i = 0, field = 0; i < values.count(); ++i) {
        out = write(out, PyTuple_GET_ITEM(self->pieces, field), false);
        const Value& value = values[i];
        out = value.kind == Value::decimal ? copy(out, value.digits, value.length)
                                           : write(out, value.text, value.kind == Value::escaped);
        if (++field == self->count) {
            out = write(out, PyTuple_GET_ITEM(self->pieces, field), false);
            field = 0;
        }
    }
}

PyObject* text_of(const Segment* self, const Values& values) {
    Py_ssize_t length = 0;
    bool fits = !__builtin_mul_overflow(self->length, values.count() / self->count, &length);
    Py_UCS4 highest = self->highest;
    for (Py_ssize_t i = 0; i < values.count(); ++i) {
        const Value& value = values[i];
        fits &= !__builtin_add_overflow(length, value.length, &length);
        if (value.kind != Value::decimal) highest = Py_MAX(highest, PyUnicode_MAX_CHAR_VALUE(value.text));
    }
    if (!fits) return PyErr_NoMemory();
    PyObject* text = PyUnicode_New(length, values.count() ? highest : 0);
    if (!text) return nullptr;
    switch (PyUnicode_KIND(text)) {
        case PyUnicode_1BYTE_KIND: write_all(self, values, PyUnicode_1BYTE_DATA(text)); break;
        case PyUnicode_2BYTE_KIND: write_all(self, values, PyUnicode_2BYTE_DATA(text)); break;
        default: write_all(self, values, PyUnicode_4BYTE_DATA(text));
    }
    return text;
}

// ---- Pending: the rest of a call, once its value is there ----

struct Pending {
    PyObject_HEAD
    PyObject* segment;
    PyObject* arguments;  // a tuple, of a call
    PyObject* value;      // to be awaited; null while send() runs and when all is done
    Work work;
};

// Takes the function that runs now for the one that called.
void called_by(Work& work) {
    auto* const caller = PyEval_GetFrame();
    if (!caller) return;
    work.code = Owned{reinterpret_cast<PyObject*>(PyFrame_GetCode(caller))};
    work.globals = Owned{PyFrame_GetGlobals(caller)};
    work.line = PyFrame_GetLineNumber(caller);
}

// Adds a step to the traceback of the exception that is set: the line of the field it comes
// from, in the function that called, whose globals tell Jinja that the line is a template's.
// (After a wait another function runs, the one that called send() or throw().) The step of
// that function itself has the line of the call: if they are the same, it is enough.
void locate(const Segment* self, Work& work) {
    if (!self->lines || (work.rows && !work.row)) return;  // (without a row it comes from the iterator)
    PyObject* const error = PyErr_GetRaisedException();
    if (!work.code) called_by(work);
    Owned frame;
    // (segment_new() has seen that the line fits.)
    const int line = static_cast<int>(PyLong_AsLong(PyTuple_GET_ITEM(self->lines, work.field - 1)));
    if (work.code && line != work.line) {
        auto* const code = reinterpret_cast<PyCodeObject*>(work.code.get());
        const Owned file{PyUnicode_EncodeFSDefault(code->co_filename)};  // (as PyCode_NewEmpty() reads it)
        const char* const name = file ? PyUnicode_AsUTF8(code->co_name) : nullptr;
        const Owned made{name ? reinterpret_cast<PyObject*>(PyCode_NewEmpty(PyBytes_AS_STRING(file.get()), name, line)) : nullptr};
        const Owned locals{made ? PyDict_New() : nullptr};
        if (locals)
            frame = Owned{reinterpret_cast<PyObject*>(PyFrame_New(
                PyThreadState_Get(), reinterpret_cast<PyCodeObject*>(made.get()), work.globals.get(), locals.get()))};
    }
    PyErr_SetRaisedException(error);  // (in the place of one from here)
    if (frame) PyTraceBack_Here(reinterpret_cast<PyFrameObject*>(frame.get()));
}

// The text, or what waits: `self`, or a Pending made now.
PyObject* finish(Segment* segment, Work& work, Pending* self) {
    Owned value;
    switch (collect(segment, work, value)) {
        case Outcome::failed: return locate(segment, work), nullptr;
        case Outcome::done: return text_of(segment, work.values);
        case Outcome::waits: break;
    }
    if (self) {
        self->value = value.release();
        return Py_NewRef(reinterpret_cast<PyObject*>(self));
    }
    Owned arguments;
    if (!work.rows) {
        arguments = Owned{PyTuple_New(segment->count)};
        if (!arguments) return nullptr;
        for (Py_ssize_t i = 0; i < segment->count; ++i)
            PyTuple_SET_ITEM(arguments.get(), i, Py_NewRef(work.arguments[i]));
        work.arguments = &PyTuple_GET_ITEM(arguments.get(), 0);
    }
    auto* made = reinterpret_cast<Pending*>(pending_type->tp_alloc(pending_type, 0));
    if (!made) return nullptr;
    if (segment->lines) called_by(work);
    new (&made->work) Work(std::move(work));
    made->segment = Py_NewRef(reinterpret_cast<PyObject*>(segment));
    made->arguments = arguments.release();
    made->value = value.release();
    return reinterpret_cast<PyObject*>(made);
}

PyObject* pending_send(PyObject* object, PyObject* result) {
    auto* self = reinterpret_cast<Pending*>(object);
    if (!self->value) {
        PyErr_SetString(PyExc_RuntimeError, "Pending.send(): nothing waits for a value");
        return nullptr;
    }
    // (Taken: what runs below, a property of a row say, may come here again.)
    const Owned waited{std::exchange(self->value, nullptr)};
    auto* segment = reinterpret_cast<Segment*>(self->segment);
    Owned value{Py_NewRef(result)};
    // What was awaited is written whatever it is, as `escape(await value)` does.
    if (convert(segment, self->work, value, false) != Outcome::done) return locate(segment, self->work), nullptr;
    return finish(segment, self->work, self);
}

PyObject* pending_throw(PyObject* object, PyObject* error) {
    auto* self = reinterpret_cast<Pending*>(object);
    if (!PyExceptionInstance_Check(error)) {
        PyErr_SetString(PyExc_TypeError, "Pending.throw(): an exception is needed");
        return nullptr;
    }
    const Owned waited{std::exchange(self->value, nullptr)};
    PyErr_SetRaisedException(Py_NewRef(error));
    // (If nothing waited, it is over, or send() runs and may be between two rows.)
    if (waited) locate(reinterpret_cast<Segment*>(self->segment), self->work);
    return nullptr;
}

PyObject* pending_value(PyObject* object, void*) {
    auto* self = reinterpret_cast<Pending*>(object);
    if (self->value) return Py_NewRef(self->value);
    PyErr_SetString(PyExc_AttributeError, "nothing waits for a value");
    return nullptr;
}

int pending_traverse(PyObject* object, visitproc visit, void* arg) {
    auto* self = reinterpret_cast<Pending*>(object);
    Py_VISIT(Py_TYPE(object));
    // (The texts in work.values can be part of no cycle.)
    for (auto* held : {self->segment, self->arguments, self->value, self->work.rows.get(), self->work.row.get(),
                       self->work.globals.get()})
        Py_VISIT(held);
    return 0;
}

int pending_clear(PyObject* object) {
    // What send() puts here can be younger than the Pending and hold it: a coroutine that has
    // it as an argument, a row that is a tuple. Nothing else in such a cycle can be cleared.
    // (Without a value send() and throw() use none of this.)
    auto* self = reinterpret_cast<Pending*>(object);
    Py_CLEAR(self->value);
    self->work.row = Owned{};
    self->work.rows = Owned{};
    return 0;
}

void pending_dealloc(PyObject* object) {
    auto* self = reinterpret_cast<Pending*>(object);
    auto* type = Py_TYPE(object);
    PyObject_GC_UnTrack(object);
    Py_CLEAR(self->value);
    self->work.~Work();
    Py_CLEAR(self->arguments);
    Py_CLEAR(self->segment);
    type->tp_free(object);
    Py_DECREF(type);
}

// ---- The type Segment ----

// (A Segment that is the property its own field asks for calls itself until the stack is full,
// as operator.attrgetter() does; no template makes one.)
PyObject* segment_call(PyObject* object, PyObject* const* arguments, size_t given, PyObject* keywords) {
    auto* self = reinterpret_cast<Segment*>(object);
    if (PyVectorcall_NARGS(given) != self->count || (keywords && PyTuple_GET_SIZE(keywords)))
        return PyErr_Format(PyExc_TypeError, "a Segment of %zd fields takes that many arguments", self->count);
    Work work;
    work.arguments = arguments;
    return finish(self, work, nullptr);
}

PyObject* segment_rows(PyObject* object, PyObject* iterable) {
    Work work;
    work.rows = Owned{PyObject_GetIter(iterable)};
    return work.rows ? finish(reinterpret_cast<Segment*>(object), work, nullptr) : nullptr;
}

PyObject* segment_new(PyTypeObject* type, PyObject* arguments, PyObject* keywords) {
    static const char* names[] = {"pieces", "fields", "markup", "escape", "undefined", "lines", nullptr};
    PyObject *pieces, *fields, *markup, *escapes, *undefined, *lines = nullptr;
    if (!PyArg_ParseTupleAndKeywords(arguments, keywords, "O!O!O!OO|O!:Segment", const_cast<char**>(names),
                                     &PyTuple_Type, &pieces, &PyTuple_Type, &fields, &PyType_Type, &markup, &escapes,
                                     &undefined, &PyTuple_Type, &lines))
        return nullptr;
    const Py_ssize_t count = PyTuple_GET_SIZE(fields);
    if (!PyType_IsSubtype(reinterpret_cast<PyTypeObject*>(markup), &PyUnicode_Type) || !PyCallable_Check(escapes)
        || !PyCallable_Check(undefined))
        return PyErr_Format(PyExc_TypeError, "Segment: markup is a type of str, escape and undefined are callable");
    if (count < 1 || count > 64 || PyTuple_GET_SIZE(pieces) != count + 1)
        return PyErr_Format(PyExc_ValueError, "Segment: 1 to 64 fields, and one piece more than fields");
    if (lines && PyTuple_GET_SIZE(lines) != count)
        return PyErr_Format(PyExc_ValueError, "Segment: a line for each field");
    for (Py_ssize_t i = 0; lines && i < count; ++i) {
        PyObject* const given = PyTuple_GET_ITEM(lines, i);  // (locate() reads it again: no __index__ then)
        if (!PyLong_Check(given)) return PyErr_Format(PyExc_TypeError, "Segment: lines are int");
        const long line = PyLong_AsLong(given);
        if (line == -1 && PyErr_Occurred()) return nullptr;
        if (line < 1 || line > INT32_MAX) return PyErr_Format(PyExc_ValueError, "Segment: %ld is no line", line);
    }
    Py_ssize_t length = 0;
    Py_UCS4 highest = 0;
    uint64_t methods = 0;
    for (Py_ssize_t i = 0; i <= count; ++i) {
        PyObject* piece = PyTuple_GET_ITEM(pieces, i);
        PyObject* field = i < count ? PyTuple_GET_ITEM(fields, i) : Py_None;
        if (!PyUnicode_Check(piece) || (field != Py_None && !PyUnicode_CheckExact(field)))
            return PyErr_Format(PyExc_TypeError, "Segment: pieces are str, fields are str or None");
        if (__builtin_add_overflow(length, PyUnicode_GET_LENGTH(piece), &length)) return PyErr_NoMemory();
        highest = Py_MAX(highest, PyUnicode_MAX_CHAR_VALUE(piece));
        // (Also for an attribute of the type only, mro say: getattr() finds the key then.)
        if (field != Py_None && PyObject_HasAttr(reinterpret_cast<PyObject*>(&PyDict_Type), field))
            methods |= uint64_t{1} << i;
    }
    auto* self = reinterpret_cast<Segment*>(type->tp_alloc(type, 0));
    if (!self) return nullptr;
    self->pieces = Py_NewRef(pieces);
    self->fields = Py_NewRef(fields);
    self->markup = Py_NewRef(markup);
    self->escape = Py_NewRef(escapes);
    self->undefined = Py_NewRef(undefined);
    self->lines = Py_XNewRef(lines);
    self->count = count;
    self->length = length;
    self->highest = highest;
    self->methods = methods;
    self->call = segment_call;
    return reinterpret_cast<PyObject*>(self);
}

int segment_traverse(PyObject* object, visitproc visit, void* arg) {
    auto* self = reinterpret_cast<Segment*>(object);
    Py_VISIT(Py_TYPE(object));
    for (auto* held : {self->pieces, self->fields, self->markup, self->escape, self->undefined, self->lines})
        Py_VISIT(held);
    return 0;
}

void segment_dealloc(PyObject* object) {
    auto* self = reinterpret_cast<Segment*>(object);
    auto* type = Py_TYPE(object);
    PyObject_GC_UnTrack(object);
    for (auto* held : {self->pieces, self->fields, self->markup, self->escape, self->undefined, self->lines})
        Py_XDECREF(held);
    type->tp_free(object);
    Py_DECREF(type);
}

PyMethodDef segment_methods[] = {
    {"rows", segment_rows, METH_O,
     "rows(iterable): the text of every row in turn; each is all the arguments of its call."},
    {nullptr, nullptr, 0, nullptr},
};
PyMemberDef segment_members[] = {
    {"__vectorcalloffset__", Py_T_PYSSIZET, offsetof(Segment, call), Py_READONLY, nullptr},
    {nullptr, 0, 0, 0, nullptr},
};
PyType_Slot segment_slots[] = {
    {Py_tp_doc, const_cast<char*>(
        "Segment(pieces, fields, markup, escape, undefined, lines=...)\n\n"
        "A stretch of a template's output: its texts, and between two of them the value of a field.\n"
        "Called with an argument for each field, it returns the text, or a Pending when a value has\n"
        "to be awaited. A field is a name, taken from its argument, or None: the argument itself.")},
    {Py_tp_new, reinterpret_cast<void*>(segment_new)},
    {Py_tp_dealloc, reinterpret_cast<void*>(segment_dealloc)},
    {Py_tp_traverse, reinterpret_cast<void*>(segment_traverse)},
    {Py_tp_call, reinterpret_cast<void*>(PyVectorcall_Call)},
    {Py_tp_methods, segment_methods},
    {Py_tp_members, segment_members},
    {0, nullptr},
};
PyMethodDef pending_methods[] = {
    {"send", pending_send, METH_O,
     "send(result): goes on with what awaiting `value` gave; the text, or a Pending again."},
    {"throw", pending_throw, METH_O,
     "throw(error): raises what awaiting `value` raised, with the field's line in its traceback."},
    {nullptr, nullptr, 0, nullptr},
};
PyGetSetDef pending_attributes[] = {
    {"value", pending_value, nullptr, "What to await.", nullptr},
    {nullptr, nullptr, nullptr, nullptr, nullptr},
};
PyType_Slot pending_slots[] = {
    {Py_tp_doc, const_cast<char*>("A Segment's text that waits for a value.")},
    {Py_tp_dealloc, reinterpret_cast<void*>(pending_dealloc)},
    {Py_tp_traverse, reinterpret_cast<void*>(pending_traverse)},
    {Py_tp_clear, reinterpret_cast<void*>(pending_clear)},
    {Py_tp_methods, pending_methods},
    {Py_tp_getset, pending_attributes},
    {0, nullptr},
};
PyType_Spec segment_spec = {"oldman_server.segment.Segment", static_cast<int>(sizeof(Segment)), 0,
                            Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC | Py_TPFLAGS_HAVE_VECTORCALL | Py_TPFLAGS_IMMUTABLETYPE,
                            segment_slots};
PyType_Spec pending_spec = {"oldman_server.segment.Pending", static_cast<int>(sizeof(Pending)), 0,
                            Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC | Py_TPFLAGS_DISALLOW_INSTANTIATION
                                | Py_TPFLAGS_IMMUTABLETYPE,
                            pending_slots};
PyModuleDef definition = {PyModuleDef_HEAD_INIT, "segment", nullptr, -1,
                          nullptr, nullptr, nullptr, nullptr, nullptr};

}  // namespace

PyMODINIT_FUNC PyInit_segment() {
    Owned module{PyModule_Create(&definition)};
    const Owned inspect{PyImport_ImportModule("inspect")};
    if (!module || !inspect || !(isawaitable = PyObject_GetAttrString(inspect.get(), "isawaitable"))) return nullptr;
    if (!(obj_and_name = Py_BuildValue("(ss)", "obj", "name"))) return nullptr;
    const Owned segment{PyType_FromSpec(&segment_spec)};
    if (!segment || PyModule_AddObjectRef(module.get(), "Segment", segment.get()) < 0) return nullptr;
    pending_type = reinterpret_cast<PyTypeObject*>(PyType_FromSpec(&pending_spec));
    if (!pending_type || PyModule_AddObjectRef(module.get(), "Pending", reinterpret_cast<PyObject*>(pending_type)) < 0)
        return nullptr;
    return module.release();
}
